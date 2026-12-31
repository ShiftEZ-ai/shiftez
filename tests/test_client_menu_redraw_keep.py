"""D-057/D-172: action menus built with the shared dom.ts menu() (including Export Presets and Schedule Rota/Schedule
tools) stay open across background redraws that replace their opener button, re-anchor to the replacement opener,
refresh their live menuSource entries with a live close callback, preserve focus (including by data-view-key), and
never bypass menu() for custom ⋯ action menus. Real compiled client modules in Node + source audit."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_menu_keep import DESCENDANTS, SELECTORS
from .test_client_toast_save import FAKE_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def _strip_comments(text: str) -> str:
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    return re.sub(r'(?m)(^|[^:\'"`\\])//.*$', r'\1', text)


# Dialog + storage + CustomEvent shims for running the real exportDialog() in Node (after FAKE_DOM).
EXPORT_DIALOG_SHIM = """
// Dialog + storage + CustomEvent shims for running real exportDialog() in Node.
N.prototype.showModal=function(){this.open=true;this.setAttribute('open','');};
N.prototype.close=function(){this.open=false;this.removeAttribute('open');this.dispatchEvent(new Event('close'));};
N.prototype.replaceWith=function(...ns){const p=this.parentElement;if(!p)return;const i=p.kids.indexOf(this);
  this.parentElement=null;p.kids.splice(i,1,...ns.map(n=>p._adopt(n)));};
N.prototype.cloneNode=function(){const c=new N(this.tagName.toLowerCase(),this._t);c.attrs={...this.attrs};return c;};
Object.defineProperty(N.prototype,'lastChild',{get(){return this.kids.at(-1)||null;}});
globalThis.CSS={escape:s=>s.replace(/[^\\w-]/g,'\\\\$&')};
globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;globalThis.HTMLSelectElement=N;globalThis.HTMLTextAreaElement=N;globalThis.HTMLTableElement=class extends N{};
globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
globalThis.sessionStorage={getItem:()=>null,setItem(){},removeItem(){}};
"""


def test_migrated_menu_follows_replacement_opener_refreshes_entries_and_handles_stale_click(client_modules):
    dom_url = (client_modules / 'dom.js').as_uri()
    script = FAKE_DOM + SELECTORS + DESCENDANTS + f"""
const dom=await import({json.dumps(dom_url)});
const bar=document.createElement('div');bar.className='planner-bar';body.append(bar);
const state={{rev:1,changes:1,showExtra:false}},ran=[];
const entries=(close)=>[
  {{group:'Check',items:[
    dom.menuItem('Rules in this rota','rules',()=>{{close();ran.push('rules v'+state.rev);}},{{'data-view-key':'item:rules'}},state.changes+' change'+(state.changes===1?'':'s')),
    dom.menuItem('Fix list','check',()=>{{close();ran.push('fix v'+state.rev);}},{{'data-view-key':'item:fix'}},'v'+state.rev),
  ]}},
  ...(state.showExtra?['separator',dom.menuItem('Archive…','inbox',()=>{{close();ran.push('archive v'+state.rev);}},{{class:'danger','data-view-key':'item:archive'}})]:[]),
];
const draw=(keepPresent=true)=>{{
  if(!keepPresent){{bar.replaceChildren();return null;}}
  const b=dom.opens(dom.iconButton('Rota tools','dots',()=>dom.menu(b,'Rota tools',entries,{{placement:'below-end',cls:'sched-tools',keep:'.planner-bar button[data-rota-tools="r1"]'}}),{{class:'bare','data-rota-tools':'r1'}}),'menu');
  dom.menuSource(b,(_a,close)=>entries(close));
  bar.replaceChildren(b);
  return b;
}};
const menu=()=>body.querySelector('[role=menu]'),items=()=>[...(menu()?.querySelectorAll('[role^=menuitem]')||[])];
const out={{}};

// 1. Open, focus Rules item, then redraw the bar (replacing opener button) with updated state and extra entry.
let first=draw();first.click();const panel=menu();items()[0].focus();
out.opened={{role:panel.getAttribute('role'),cls:panel.classList.contains('sched-tools'),expanded:first.getAttribute('aria-expanded'),count:items().length}};
state.rev=2;state.changes=3;state.showExtra=true;
let second=draw();await frames();
out.redrawn={{samePanel:menu()===panel,oldExpanded:first.getAttribute('aria-expanded'),newExpanded:second.getAttribute('aria-expanded'),
  labels:items().map(x=>x.textContent),focusKey:document.activeElement.getAttribute('data-view-key'),inMenu:panel.contains(document.activeElement)}};

// 2. Live refresh in place while opener stays connected (e.g. async preset/count reload).
state.rev=3;state.changes=4;
const refreshed=dom.refreshMenu(bar);
out.refreshed={{ok:refreshed,samePanel:menu()===panel,labels:items().map(x=>x.textContent),focusKey:document.activeElement.getAttribute('data-view-key')}};

// 3. Clicking a refreshed HTMLElement entry uses the live close callback and runs v3 (never stale v1).
items()[0].click();await frames();
out.acted={{ran:[...ran],closed:!menu(),expanded:second.getAttribute('aria-expanded')}};

// 4. Stale pre-built menuItem clicked in the instant between a redraw and the hand-over runs the replacement item.
ran.length=0;second.click();const staleFix=items()[1];
state.rev=4;let third=draw();
staleFix.click();await frames();
out.staleClick={{ran:[...ran],closed:!menu(),expanded:third.getAttribute('aria-expanded')}};

// 5. Escape returns focus to the replacement opener after a redraw.
third.click();let fourth=draw();await frames();
dom.closePopover();
out.escape={{closed:!menu(),expanded:fourth.getAttribute('aria-expanded'),focused:document.activeElement===fourth}};

// 6. Opener disappears on redraw -> menu closes cleanly.
fourth.click();draw(false);await frames();
out.gone={{closed:!menu()}};

console.log(JSON.stringify(out));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['opened'] == {'role': 'menu', 'cls': True, 'expanded': 'true', 'count': 2}
    assert got['redrawn'] == {
        'samePanel': True, 'oldExpanded': 'false', 'newExpanded': 'true',
        'labels': ['Rules in this rota3 changes', 'Fix listv2', 'Archive…'],
        'focusKey': 'item:rules', 'inMenu': True,
    }
    assert got['refreshed'] == {
        'ok': True, 'samePanel': True,
        'labels': ['Rules in this rota4 changes', 'Fix listv3', 'Archive…'],
        'focusKey': 'item:rules',
    }
    assert got['acted'] == {'ran': ['rules v3'], 'closed': True, 'expanded': 'false'}
    assert got['staleClick'] == {'ran': ['fix v4'], 'closed': True, 'expanded': 'false'}
    assert got['escape'] == {'closed': True, 'expanded': 'false', 'focused': True}
    assert got['gone'] == {'closed': True}


def test_export_preset_menu_stays_open_and_refreshes_across_opener_redraw(client_modules):
    dom_url = (client_modules / 'dom.js').as_uri()
    export_url = (client_modules / 'schedule_export.js').as_uri()
    script = FAKE_DOM + SELECTORS + DESCENDANTS + f"""
{EXPORT_DIALOG_SHIM}let serverViews=[{{id:'v1',name:'Desk sheet',scope:'department',revision:1,definition:{{schema_version:1,print:{{paper:'a4',orientation:'landscape',margins:'normal'}}}}}}];
globalThis.fetch=async(url)=>new Response(JSON.stringify({{views:serverViews,defaults:{{personal_set:false,personal_view_id:null,department_set:false,department_view_id:null}}}}),{{headers:{{'Content-Type':'application/json'}}}});

const dom=await import({json.dumps(dom_url)});
const exp=await import({json.dumps(export_url)});
const view=document.createElement('div');
exp.exportDialog({{
  views:[],days:['2026-10-01','2026-10-07'],rota:false,canShare:true,
  draw:async()=>[{{title:'Week',period:'1–7 Oct',department:'Dept',status:'Published',draft:false,by:'Role',filters:[],view}}],
  restore(){{}},
}});
await frames();await frames();
const dialog=body.querySelector('dialog');
const presetRow=()=>dialog.querySelector('.export-preset-row');
const presetBtn=()=>dialog.querySelector('.export-preset');
const menu=()=>dialog.querySelector('[role=menu]')||body.querySelector('[role=menu]');
const radioKeys=()=>[...(menu()?.querySelectorAll('[role=menuitemradio]')||[])].map(x=>x.getAttribute('data-view-key'));
const savedKeys=()=>radioKeys().filter(k=>k?.startsWith('saved:'));
const out={{}};

// 1. Open the Presets menu through the real button.
const oldBtn=presetBtn();oldBtn.click();await frames();
const panel=menu();
const savedChoice=panel.querySelector('[data-view-key="saved:v1"]');
savedChoice.focus();
out.opened={{open:!!panel,role:panel.getAttribute('role'),label:panel.getAttribute('aria-label'),
  expanded:oldBtn.getAttribute('aria-expanded'),hasBuiltins:radioKeys().some(k=>k?.startsWith('builtin:')),
  saved:savedKeys(),focusKey:document.activeElement.getAttribute('data-view-key')}};

// 2. Live reload while open refreshes items in place (refreshMenu) and preserves data-view-key focus.
serverViews=[...serverViews,{{id:'v2',name:'Wall chart',scope:'department',revision:1,definition:{{schema_version:1,print:{{paper:'a3',orientation:'landscape',margins:'narrow'}}}}}}];
window.dispatchEvent(new CustomEvent('rota-saved',{{detail:{{kind:'table_view.create'}}}}));
await frames();await frames();
out.reloaded={{samePanel:menu()===panel,saved:savedKeys(),focusKey:document.activeElement.getAttribute('data-view-key')}};

// 3. Background redraw replaces the opener DOM element inside .export-dialog: menu stays open, re-anchors, keeps focus.
const replacement=document.createElement('button');
replacement.setAttribute('type','button');replacement.className='button secondary export-preset';
oldBtn.replaceWith(replacement);
await frames();
out.afterRedraw={{samePanel:menu()===panel,oldExpanded:oldBtn.getAttribute('aria-expanded'),
  newExpanded:replacement.getAttribute('aria-expanded'),saved:savedKeys(),
  focusKey:document.activeElement.getAttribute('data-view-key'),inMenu:panel.contains(document.activeElement)}};

// 4. Closing returns focus to the replacement opener.
dom.closePopover();
out.closed={{closed:!menu(),expanded:replacement.getAttribute('aria-expanded'),focused:document.activeElement===replacement}};

// 5. Reopen on the real opener, then remove the preset opener (e.g. tabular format) -> menu closes cleanly.
replacement.replaceWith(oldBtn);
oldBtn.click();await frames();
presetRow().replaceChildren();
await frames();
out.removed={{closed:!menu()}};

console.log(JSON.stringify(out));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['opened'] == {
        'open': True, 'role': 'menu', 'label': 'Presets',
        'expanded': 'true', 'hasBuiltins': True,
        'saved': ['saved:v1'], 'focusKey': 'saved:v1',
    }
    assert got['reloaded'] == {
        'samePanel': True, 'saved': ['saved:v1', 'saved:v2'], 'focusKey': 'saved:v1',
    }
    assert got['afterRedraw'] == {
        'samePanel': True, 'oldExpanded': 'false', 'newExpanded': 'true',
        'saved': ['saved:v1', 'saved:v2'], 'focusKey': 'saved:v1', 'inMenu': True,
    }
    assert got['closed'] == {'closed': True, 'expanded': 'false', 'focused': True}
    assert got['removed'] == {'closed': True}


def test_export_presets_and_defaults_come_from_one_shared_read_and_refresh_on_saved_view_change(client_modules):
    """The dialog's presets and their defaults come from table_view.ts's one cached saved-view read (no second read
    beside it); a saved-view change reads once afresh, any other save reads nothing."""
    export_url = (client_modules / 'schedule_export.js').as_uri()
    table_url = (client_modules / 'table_view.js').as_uri()
    script = FAKE_DOM + SELECTORS + DESCENDANTS + EXPORT_DIALOG_SHIM + f"""
const preset=(id,name,paper)=>({{id,name,scope:'department',revision:1,definition:{{schema_version:1,print:{{paper,orientation:'landscape',margins:'normal'}}}}}});
let serverViews=[preset('v1','Desk sheet','a4'),preset('v2','Wall chart','a3')],departmentDefault='v2';
const reads=[];
globalThis.fetch=async(url)=>{{if(String(url).includes('/api/table-views'))reads.push(String(url));
  return new Response(JSON.stringify({{views:serverViews,defaults:{{personal_set:false,personal_view_id:null,department_set:true,department_view_id:departmentDefault}}}}),{{headers:{{'Content-Type':'application/json'}}}});}};
const exp=await import({json.dumps(export_url)});
const tv=await import({json.dumps(table_url)});
const view=document.createElement('div');
exp.exportDialog({{
  views:[],days:['2026-10-01','2026-10-07'],rota:false,canShare:true,
  draw:async()=>[{{title:'Week',period:'1–7 Oct',department:'Dept',status:'Published',draft:false,by:'Role',filters:[],view}}],
  restore(){{}},
}});
await frames();await frames();
const dialog=body.querySelector('dialog');
const menu=()=>dialog.querySelector('[role=menu]')||body.querySelector('[role=menu]');
const ticked=()=>[...(menu()?.querySelectorAll('[role=menuitemradio][aria-checked="true"]')||[])].map(x=>x.getAttribute('data-view-key'));
const saved=()=>[...(menu()?.querySelectorAll('[role=menuitemradio]')||[])].map(x=>x.getAttribute('data-view-key')).filter(k=>k?.startsWith('saved:'));
const out={{}};
dialog.querySelector('.export-preset').click();await frames();
out.opened={{reads:reads.length,saved:saved(),ticked:ticked()}};
// Another reader of the same list joins the cached read: no request of its own.
out.shared={{views:(await tv.fetchViews('schedule_print')).map(v=>v.id),reads:reads.length}};
// A save that is not a saved-view change keeps the read.
window.dispatchEvent(new CustomEvent('rota-saved',{{detail:{{kind:'duty.create'}}}}));
await frames();await frames();
out.otherSave={{reads:reads.length}};
// A saved-view change reads once afresh: the new preset shows in the open menu.
serverViews=[...serverViews,preset('v3','Handover','a4')];departmentDefault='v3';
window.dispatchEvent(new CustomEvent('rota-saved',{{detail:{{kind:'table_view.create'}}}}));
await frames();await frames();
out.changed={{reads:reads.length,saved:saved(),ticked:ticked(),
  shared:(await tv.fetchViewList('schedule_print')).defaults.department_view_id}};
out.after={{reads:reads.length}};
console.log(JSON.stringify(out));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    # One read on opening; its own defaults open the department's default preset.
    assert got['opened'] == {'reads': 1, 'saved': ['saved:v1', 'saved:v2'], 'ticked': ['saved:v2']}
    assert got['shared'] == {'views': ['v1', 'v2'], 'reads': 1}
    assert got['otherSave'] == {'reads': 1}
    # The chosen preset stays chosen (a default applies only on opening); the new list and defaults are one snapshot.
    assert got['changed'] == {'reads': 2, 'saved': ['saved:v1', 'saved:v2', 'saved:v3'], 'ticked': ['saved:v2'], 'shared': 'v3'}
    assert got['after'] == {'reads': 2}


def test_no_custom_dots_or_unaccounted_popover_menu_bypasses_shared_menu():
    """Audit guard: zero ⋯ ('dots') action triggers call popover() directly, schedule_export.ts and app.ts
    Rota/Schedule tools use menu() + keep + menuSource, and no unexpected role:'menu' exists outside dom.ts."""
    dots_popover_hits = []
    role_menu_counts = {}
    for path in sorted(SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        src = _strip_comments(path.read_text(encoding='utf-8'))
        for m in re.finditer(r"iconButton\([^)]*,\s*'dots'\s*,[^;\n]*\bpopover\(", src):
            dots_popover_hits.append(f'{path.name}: {m.group(0)[:80]}')
        n = len(re.findall(r"role:'menu'", src))
        if n and path.name != 'dom.ts':
            role_menu_counts[path.name] = n

    assert not dots_popover_hits, f'Custom ⋯ menus must use dom.ts menu() instead of popover(): {dots_popover_hits}'

    # Only these non-dom.ts files legitimately contain role:'menu':
    # - app.ts: 1 (accountMenu composite popover with avatar header + segmented Appearance radio group)
    # - planner_week.ts: 1 (inline shortcuts list inside docked side panel body, not a popover)
    # - table_menu.ts: 1 (columnHeader with its own keep/handOver and in-place Filter view)
    # - table_view.ts: 3 (optionMenu, Find a record, Saved views toolbar popovers)
    assert role_menu_counts == {
        'app.ts': 1,
        'planner_week.ts': 1,
        'table_menu.ts': 1,
        'table_view.ts': 3,
    }, f'Unexpected custom role:"menu" outside dom.ts: {role_menu_counts}'

    export_src = _strip_comments((SRC / 'schedule_export.ts').read_text(encoding='utf-8'))
    assert "role:'menu'" not in export_src
    assert 'menuSource(' in export_src
    assert "keep:'.export-dialog .export-preset'" in export_src or 'keep:PRESET_KEEP' in export_src

    app_src = _strip_comments((SRC / 'app.ts').read_text(encoding='utf-8'))
    assert "adoptPopover('rota-tools:" not in app_src
    assert "adoptPopover('schedule-tools'" not in app_src
    assert "data-rota-tools" in app_src
    assert "data-schedule-tools" in app_src


def test_held_press_defers_kept_menu_and_column_menu_refresh_until_release(client_modules):
    """Issues #5098/#5587: while a pointer is held on an open kept menu or column menu item, redraws and
    refreshMenu() defer replacing the menu DOM; clicking flushes and runs the latest item (even when its hint text
    changed), while canceling updates the menu once the press ends."""
    dom_url = (client_modules / 'dom.js').as_uri()
    tm_url = (client_modules / 'table_menu.js').as_uri()
    script = FAKE_DOM + SELECTORS + DESCENDANTS + f"""
// Wire real document capture listeners so wirePresses() tracks pointerdown/pointerup/pointercancel/click in Node.
const docTarget=new EventTarget();
document.addEventListener=(t,f,o)=>docTarget.addEventListener(t,f,o);
document.removeEventListener=(t,f,o)=>docTarget.removeEventListener(t,f,o);
document.elementFromPoint=()=>null;
globalThis.getComputedStyle=()=>({{overflowX:'visible',getPropertyValue:()=>''}});
globalThis.Element=N;globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;
N.prototype.getBoundingClientRect=function(){{return {{left:0,top:0,right:100,bottom:30,width:100,height:30}};}};
const fireDoc=(type,target,extra={{}})=>{{
  const ev=Object.assign(new Event(type),{{pointerId:1,pointerType:'mouse',button:0,clientX:10,clientY:10,detail:1,...extra}});
  Object.defineProperty(ev,'target',{{value:target}});
  docTarget.dispatchEvent(ev);
}};

const dom=await import({json.dumps(dom_url)});
const tm=await import({json.dumps(tm_url)});
const out={{}};

// 1. Kept menu: opener redraw + refreshMenu while held -> held node stays connected; release click runs latest item
//    even though its hint text changed from "1 change" to "4 changes".
const bar=document.createElement('div');bar.className='planner-bar';body.append(bar);
const state={{rev:1,changes:1}},ran=[];
const entries=close=>[
  dom.menuItem('Rules in this rota','rules',()=>{{close();ran.push('rules v'+state.rev);}},{{}},state.changes+' change'+(state.changes===1?'':'s')),
  dom.menuItem('Print or export…','printer',()=>{{close();ran.push('print v'+state.rev);}}),
];
const drawBar=()=>{{
  const b=dom.opens(dom.iconButton('Rota tools','dots',()=>dom.menu(b,'Rota tools',entries,{{placement:'below-end',keep:'.planner-bar button[data-rota-tools="r1"]'}}),{{'data-rota-tools':'r1'}}),'menu');
  dom.menuSource(b,(_a,close)=>entries(close));
  bar.replaceChildren(b);return b;
}};
let b=drawBar();b.click();
const menu=()=>body.querySelector('[role=menu]'),items=()=>[...(menu()?.querySelectorAll('[role^=menuitem]')||[])];
const held=items()[0];
fireDoc('pointerdown',held);
state.rev=2;state.changes=3;b=drawBar();dom.closeOrphanPopover();
state.rev=3;state.changes=4;dom.refreshMenu(bar);
out.heldDuringRefresh={{connected:held.isConnected,pressing:dom.pressing(menu()),labelsWhileHeld:items().map(x=>x.textContent)}};
fireDoc('pointerup',held);held.click();await frames();
out.afterReleaseClick={{ran:[...ran],closed:!menu(),expanded:b.getAttribute('aria-expanded')}};

// 2. Canceling a held press (pointercancel) flushes the deferred menu refresh in place without acting.
ran.length=0;b.click();const held2=items()[1];
fireDoc('pointerdown',held2);
state.rev=4;state.changes=9;b=drawBar();dom.closeOrphanPopover();
const connectedBeforeCancel=held2.isConnected;
fireDoc('pointercancel',held2);await frames();
out.afterCancel={{connectedBeforeCancel,ran:[...ran],open:!!menu(),labelsAfterCancel:items().map(x=>x.textContent)}};
dom.closePopover();

// 3. Column menu (table_menu.ts): held press defers refill on header redraw and executes fresh item on release.
const host=document.createElement('div');host.setAttribute('data-table','t1');body.append(host);
let colVer=1,colWrap=false;const colRan=[];
const drawCol=()=>{{
  const thead=document.createElement('thead'),tr=document.createElement('tr'),th=document.createElement('th');
  th.setAttribute('data-col','who');
  th.append(tm.columnHeader({{label:'Who',wrap:{{on:colWrap,set:on=>colRan.push('wrap '+on+' v'+colVer)}},keep:'[data-table="t1"] thead th[data-col="who"] > .dt-sort'}}));
  tr.append(th);thead.append(tr);host.replaceChildren(thead);
}};
drawCol();host.querySelector('.dt-sort').click();
const colPop=()=>body.querySelector('.dt-col-pop'),wrapItem=()=>[...(colPop()?.querySelectorAll('[role=menuitemcheckbox]')||[])].find(x=>x.textContent==='Wrap this column');
const heldCol=wrapItem();
fireDoc('pointerdown',heldCol);
colVer=2;colWrap=true;drawCol();dom.closeOrphanPopover();
const colConnected=heldCol.isConnected;
fireDoc('pointerup',heldCol);heldCol.click();await frames();
out.colMenu={{connectedDuringRedraw:colConnected,ran:[...colRan],closed:!colPop()}};

// 4. wirePresses tracks .dt-open rows and .dt-edit cells, excluding embedded text inputs inside .dt-editor.
const tr=document.createElement('tr');tr.className='dt-open';
const tdPlain=document.createElement('td'),tdEdit=document.createElement('td');tdEdit.className='dt-edit';
const editor=document.createElement('div');editor.className='dt-editor';
const textInput=document.createElement('input');textInput.setAttribute('type','text');editor.append(textInput);tdEdit.append(editor);
tr.append(tdPlain,tdEdit);body.append(tr);
fireDoc('pointerdown',tdPlain);const rowPressed=dom.pressing(tr);fireDoc('pointercancel',tdPlain);
fireDoc('pointerdown',tdEdit);const cellPressed=dom.pressing(tr);fireDoc('pointercancel',tdEdit);
fireDoc('pointerdown',textInput);const inputPressed=dom.pressing(tr);fireDoc('pointercancel',textInput);
out.tablePresses={{rowPressed,cellPressed,inputPressed}};

console.log(JSON.stringify(out));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['heldDuringRefresh'] == {
        'connected': True, 'pressing': True,
        'labelsWhileHeld': ['Rules in this rota1 change', 'Print or export…'],
    }
    assert got['afterReleaseClick'] == {'ran': ['rules v3'], 'closed': True, 'expanded': 'false'}
    assert got['afterCancel'] == {
        'connectedBeforeCancel': True, 'ran': [], 'open': True,
        'labelsAfterCancel': ['Rules in this rota9 changes', 'Print or export…'],
    }
    assert got['colMenu'] == {'connectedDuringRedraw': True, 'ran': ['wrap false v2'], 'closed': True}
    assert got['tablePresses'] == {'rowPressed': True, 'cellPressed': True, 'inputPressed': False}
