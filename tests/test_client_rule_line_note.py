"""Compiled client tests for suppressing redundant rule-name line notes while retaining line-specific notes."""
import json
import subprocess

from .test_client_menu_keep import SELECTORS
from .test_client_reach_list_repaint import CLONE
from .test_client_toast_save import FAKE_DOM

PREAMBLE = FAKE_DOM + SELECTORS + CLONE + r"""
// The rule page's table (in words is the page's own default; the statement tests cover it).
globalThis.localStorage={getItem:k=>k==='rota.rules.lines'?'table':null,setItem(){},removeItem(){}};
globalThis.sessionStorage=globalThis.localStorage;
globalThis.getComputedStyle=()=>({getPropertyValue:()=>''});
globalThis.CSS={escape:s=>String(s)};
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.HTMLButtonElement=N;globalThis.HTMLInputElement=N;
globalThis.HTMLSelectElement=N;globalThis.HTMLTextAreaElement=N;
for(const k of ['placeholder'])Object.defineProperty(N.prototype,k,{get(){return this.attrs[k]??'';},set(v){this.attrs[k]=String(v);}});
const prevMatches=N.prototype.matches;
N.prototype.matches=function(s){
  if(s.split(',').some(p=>/^h[1-6]$/i.test(p.trim())))return this.tagName===s.trim().toUpperCase();
  return prevMatches.call(this,s);
};
const prevSetAttr=N.prototype.setAttribute;
N.prototype.setAttribute=function(k,v){
  prevSetAttr.call(this,k,v);
  if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v);
};
N.prototype.checkValidity=function(){return !this._validity;};
N.prototype.reportValidity=function(){return !this._validity;};
N.prototype.setCustomValidity=function(msg){this._validity=String(msg||'');};
Object.defineProperty(N.prototype,'validity',{get(){return {valid:!this._validity,customError:!!this._validity};}});
Object.defineProperty(N.prototype,'validationMessage',{get(){return this._validity||'';}});
N.prototype.replaceWith=function(...ns){
  const p=this.parentElement;if(!p)return;
  const i=p.kids.indexOf(this);if(i<0)return;
  this.parentElement=null;
  p.kids.splice(i,1,...ns.map(n=>p._adopt(n)));
};
N.prototype.getBoundingClientRect=function(){return {left:0,top:0,right:600,bottom:600,width:600,height:600};};
N.prototype.scrollIntoView=function(){};
globalThis.MutationObserver=class{observe(){}disconnect(){}};
const tick=()=>new Promise(r=>setTimeout(r,15));
const settle=async(n=4)=>{for(let i=0;i<n;i++)await tick();};
const textOf=node=>(node?.textContent??'').trim();
"""


def _run_node(client_modules, body: str, payload: dict | None = None):
    modules = {name: (client_modules / f'{name}.js').as_uri() for name in ('api', 'dom', 'rule_catalogue', 'generated')}
    script = (
        PREAMBLE
        + f"const clientApi=await import({json.dumps(modules['api'])});\n"
        + f"const clientDom=await import({json.dumps(modules['dom'])});\n"
        + f"const ruleCatalogue=await import({json.dumps(modules['rule_catalogue'])});\n"
        + f"const contracts=await import({json.dumps(modules['generated'])});\n"
        + "clientDom.setWeekStart(0,'UTC');\n"
        + "const payload=JSON.parse(process.argv[1]);\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload or {})],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_display_line_note_suppresses_redundant_rule_names_and_keeps_distinct_notes(client_modules):
    cases = [
        # Identical rule name variations -> suppressed
        ('Allocation order', 'Allocation order', ''),
        ('allocation order', 'Allocation order', ''),
        ('  ALLOCATION   ORDER  ', 'Allocation order', ''),
        ('Allocation order.', 'Allocation order', ''),
        ('Allocation order:', 'Allocation order', ''),
        ('“Allocation order”', 'Allocation order', ''),
        ('"Allocation order".', 'Allocation order', ''),
        ("'Allocation order'", 'Allocation order', ''),
        # "From <rule name>" variations -> suppressed
        ('From Allocation order', 'Allocation order', ''),
        ('from allocation order', 'Allocation order', ''),
        ('  From   Allocation   order . ', 'Allocation order', ''),
        ('From: Allocation order', 'Allocation order', ''),
        ('From\nAllocation order', 'Allocation order', ''),
        ('From “Allocation order”', 'Allocation order', ''),
        ('From “Allocation order”.', 'Allocation order', ''),
        ('From “Allocation order.”', 'Allocation order', ''),
        ('From "Allocation order"', 'Allocation order', ''),
        ("From 'Allocation order'", 'Allocation order', ''),
        ('From ‘Allocation order’', 'Allocation order', ''),
        ('"From Allocation order"', 'Allocation order', ''),
        # Meaningful line-specific notes -> preserved (trimmed)
        ('Keep clinics balanced', 'Allocation order', 'Keep clinics balanced'),
        ('  Covers weekend gap  ', 'Allocation order', 'Covers weekend gap'),
        ('From Allocation order — evenings only', 'Allocation order', 'From Allocation order — evenings only'),
        ('From Allocation order: weekends only', 'Allocation order', 'From Allocation order: weekends only'),
        ('From “Allocation order” (weekends)', 'Allocation order', 'From “Allocation order” (weekends)'),
        ('From “Allocation order - First clinic”', 'Allocation order', 'From “Allocation order - First clinic”'),
        ('From Night rest policy', 'Allocation order', 'From Night rest policy'),
        ('From another source', 'Allocation order', 'From another source'),
        ('Allocation order for weekend clinics', 'Allocation order', 'Allocation order for weekend clinics'),
        # Empty / null / whitespace notes and missing rule name
        ('', 'Allocation order', ''),
        ('   \t\n ', 'Allocation order', ''),
        (None, 'Allocation order', ''),
        ('From Allocation order', '', 'From Allocation order'),
        ('From Allocation order', None, 'From Allocation order'),
        ('From Allocation order', '   ', 'From Allocation order'),
    ]
    got = _run_node(
        client_modules,
        r"""
        const results=payload.cases.map(([note,ruleName])=>ruleCatalogue.displayLineNote(note,ruleName));
        console.log(JSON.stringify(results));
        """,
        {'cases': [[n, r] for n, r, _ in cases]},
    )
    for (note, rule_name, expected), actual in zip(cases, got, strict=True):
        assert actual == expected, f'displayLineNote({note!r}, {rule_name!r}) == {actual!r}, expected {expected!r}'


def test_rule_page_renders_distinct_notes_suppresses_redundant_ones_and_keeps_stored_notes_intact(client_modules):
    got = _run_node(
        client_modules,
        r"""
        const template=contracts.RULE_CATALOGUE_V2.find(e=>e.id==='allocation_order');
        const makeLine=(id,priority,note)=>({
          id,who:null,where:null,numbers:{session_priority:{value:priority,level:'medium'}},
          weekdays:[0,1,2,3,4,5,6],settings:{},note,
        });
        const mixedLines=[
          makeLine('l-from-plain',10,'From Allocation order'),
          makeLine('l-from-quoted',20,'From “Allocation order”'),
          makeLine('l-same',30,'allocation order.'),
          makeLine('l-distinct',40,'Keep clinics balanced'),
          makeLine('l-qualified',50,'From Allocation order — evenings only'),
          makeLine('l-other-rule',60,'From Night rest policy'),
        ];
        const redundantOnlyLines=[
          makeLine('r-1',10,'From Allocation order'),
          makeLine('r-2',20,'From “Allocation order”'),
          makeLine('r-3',30,'Allocation order'),
        ];
        let activeLines=mixedLines;
        const makeEntry=lines=>({
          ...template,
          catalogue_version:2,
          rule:{id:'policy-alloc',revision:1,status:'active',definition:{rule:{kind:'catalogue',on:true,settings:{},lines}}},
          proposed:null,reach:Object.fromEntries(lines.map(l=>[l.id,3])),people:3,overlaps:0,
        });
        globalThis.fetch=async path=>{
          const p=String(path);
          if(p.startsWith('/api/rules/catalogue/allocation_order/detail')){
            return new Response(JSON.stringify({entry:makeEntry(activeLines),check:null,reach:null,day:'2026-11-20'}),
              {status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules/catalogue')){
            return new Response(JSON.stringify({
              families:[{id:template.family,name:'Preferences'}],
              entries:[makeEntry(activeLines)],day:'2026-11-20',catalogue_version:2,attention:[],
            }),{status:200,headers:{'Content-Type':'application/json'}});
          }
          if(p.startsWith('/api/rules-explained'))return new Response(JSON.stringify({at:'2026-11-20',groups:[],rules:[],conflicts:[]}),{status:200});
          if(p.startsWith('/api/table-views'))return new Response(JSON.stringify({views:[]}),{status:200});
          if(p.startsWith('/api/rules/catalogue/conversions'))return new Response(JSON.stringify({records:[]}),{status:200});
          if(p.startsWith('/api/workspaces'))return new Response(JSON.stringify({workspaces:[]}),{status:200});
          if(p.startsWith('/api/catalogues'))return new Response(JSON.stringify({services:[],locations:[],assignment_types:[]}),{status:200});
          return new Response(JSON.stringify({}),{status:200});
        };
        const makeCtx=roles=>({
          me:{identity_id:'id-1',roles,catalogue_version:2,
            organisation:{id:'org-1',week_start:0,timezone:'UTC'},
            department:{id:'dept-1',display_settings:{rule_catalogue:true}}},
          catalogues:{people:[],policies:[],exceptions:[],services:[],locations:[],assignment_types:[],categories:[],tags:[],memberships:[]},
          permits:(...k)=>k.some(x=>clientDom.hasAccess(roles,x)),
          refresh:async()=>{},navigate(){},ready:async()=>{},
        });
        const renderRule=async(roles,parts=['allocation_order'])=>{
          clientApi.clearSessionState();
          const shell=document.createElement('div');shell.className='shell';
          const work=document.createElement('div');work.className='work';
          const target=document.createElement('div');
          work.append(target);shell.append(work);body.replaceChildren(shell);
          await ruleCatalogue.ruleCataloguePage(makeCtx(roles),target,{parts,openTag(){},navigate(){}});
          await settle();
          return {shell,target};
        };

        // 1. Mixed rule: Note column renders, redundant cells are blank, meaningful notes show, stored notes stay intact.
        const beforeStored=mixedLines.map(l=>l.note);
        const mixed=await renderRule(['coordinator']);
        const mixedNoteHeaders=mixed.target.querySelectorAll('th[data-col=note]').length;
        const mixedCells=Object.fromEntries(mixed.target.querySelectorAll('tr[data-row]').map(tr=>[
          tr.dataset.line,
          textOf(tr.querySelector('td[data-col=note]')),
        ]));
        const afterStored=mixedLines.map(l=>l.note);

        // 2. All-redundant rule: Note column is hidden cleanly while stored notes remain untouched.
        activeLines=redundantOnlyLines;
        const redundantOnly=await renderRule(['coordinator']);
        const redundantHeaders=redundantOnly.target.querySelectorAll('th[data-col=note]').length;
        const redundantCells=redundantOnly.target.querySelectorAll('td[data-col=note]').length;

        // 3. Read-only line panel omits empty Note section for redundant note, and shows it for meaningful note.
        activeLines=mixedLines;
        const roRedundant=await renderRule(['auditor'],['allocation_order','l-from-quoted']);
        const roRedundantNotes=roRedundant.shell.querySelectorAll('.rc-line-panel textarea').length;
        const roDistinct=await renderRule(['auditor'],['allocation_order','l-distinct']);
        const roDistinctArea=roDistinct.shell.querySelector('.rc-line-panel textarea');
        const roDistinctValue=roDistinctArea?roDistinctArea.value:null;

        // 4. Editable line panel hides redundant note visually, preserves stored note on untouched Keep change,
        //    and persists a newly typed meaningful note (making the Note column appear).
        activeLines=redundantOnlyLines.map(l=>({...l}));
        const editable=await renderRule(['coordinator'],['allocation_order','r-2']);
        const editArea=editable.shell.querySelector('.rc-line-panel textarea');
        const initialAreaValue=editArea?editArea.value:null;
        const keepButton=editable.shell.querySelectorAll('.rc-line-panel button').find(b=>textOf(b)==='Keep change');
        keepButton.click();
        await settle();
        const entryAfterUntouchedKeep=makeEntry(activeLines);
        const draftAfterUntouchedKeep=ruleCatalogue.draftOf(entryAfterUntouchedKeep);
        const untouchedStoredNote=draftAfterUntouchedKeep.lines.find(l=>l.id==='r-2')?.note??null;
        const headersAfterUntouchedKeep=editable.target.querySelectorAll('th[data-col=note]').length;

        // Now type a distinct note and click Keep change.
        const reopenedArea=editable.shell.querySelector('.rc-line-panel textarea');
        reopenedArea.value='Night clinic priority';
        const keepButton2=editable.shell.querySelectorAll('.rc-line-panel button').find(b=>textOf(b)==='Keep change');
        keepButton2.click();
        await settle();
        const draftAfterEdit=ruleCatalogue.draftOf(entryAfterUntouchedKeep);
        const editedStoredNote=draftAfterEdit.lines.find(l=>l.id==='r-2')?.note??null;
        const headersAfterEdit=editable.target.querySelectorAll('th[data-col=note]').length;
        const editedCells=Object.fromEntries(editable.target.querySelectorAll('tr[data-row]').map(tr=>[
          tr.dataset.line,
          textOf(tr.querySelector('td[data-col=note]')),
        ]));

        console.log(JSON.stringify({
          mixedNoteHeaders,
          mixedCells,
          storedUnchanged:JSON.stringify(beforeStored)===JSON.stringify(afterStored),
          redundantHeaders,
          redundantCells,
          roRedundantNotes,
          roDistinctValue,
          initialAreaValue,
          untouchedStoredNote,
          headersAfterUntouchedKeep,
          editedStoredNote,
          headersAfterEdit,
          editedCells,
        }));
        """,
    )
    assert got['mixedNoteHeaders'] == 1
    assert got['mixedCells'] == {
        'l-from-plain': '',
        'l-from-quoted': '',
        'l-same': '',
        'l-distinct': 'Keep clinics balanced',
        'l-qualified': 'From Allocation order — evenings only',
        'l-other-rule': 'From Night rest policy',
    }
    assert got['storedUnchanged'] is True
    assert got['redundantHeaders'] == 0
    assert got['redundantCells'] == 0
    assert got['roRedundantNotes'] == 0
    assert got['roDistinctValue'] == 'Keep clinics balanced'
    assert got['initialAreaValue'] == ''
    assert got['untouchedStoredNote'] == 'From “Allocation order”'
    assert got['headersAfterUntouchedKeep'] == 0
    assert got['editedStoredNote'] == 'Night clinic priority'
    assert got['headersAfterEdit'] == 1
    assert got['editedCells'] == {
        'r-1': '',
        'r-2': 'Night clinic priority',
        'r-3': '',
    }
