"""Exercise the command menu's real scoring, redraws and delayed answers."""
from tests.test_client_read_recovery import run

PALETTE = r"""
const {openPalette}=await mod('palette.js');
const dialog=()=>document.querySelector('dialog.palette'),input=()=>dialog().querySelector('input');
const type=q=>{input().value=q;input().dispatchEvent(new Event('input'));};
const key=key=>input().dispatchEvent(Object.assign(new Event('keydown',{bubbles:true}),{key}));
const rows=()=>dialog().querySelectorAll('.palette-item');
const labels=()=>rows().map(n=>n.querySelector('.truncate').textContent);
const item=(label,keywords='',group='People',run=()=>{})=>({label,keywords,group,icon:'search',run});
"""


def test_typing_reuses_search_text_only_for_current_rows_and_menu(client_modules):
    run(client_modules, PALETTE + r"""
const normalize=String.prototype.normalize,split=String.prototype.split;
let folds=0,splits=0;
String.prototype.normalize=function(...args){if(args[0]==='NFKD'&&this.includes('sample'))folds++;return normalize.apply(this,args);};
String.prototype.split=function(...args){if(this.includes('sample'))splits++;return split.apply(this,args);};
const data=Array.from({length:50},(_,i)=>item('Sample '+i,'alias'));
const update=openPalette(data);
assert.equal(folds,0);
type('z');assert.ok(folds>0);
folds=0;type('zz');update(data.map(x=>({...x})));
assert.equal(folds,0);assert.equal(splits,0);
type('');type('zz');assert.equal(folds,0);
update(data.slice(0,1));update(data);
assert.ok(folds>0);
folds=0;type('');update(data.map(x=>({...x,keywords:'changed'})));update(data);assert.equal(folds,0);
type('zz');assert.ok(folds>0);
key('Escape');folds=0;openPalette(data);type('zz');assert.ok(folds>0);
""")


def test_unicode_word_prefixes_case_and_group_ranking_survive_edits(client_modules):
    run(client_modules, PALETTE + r"""
const data=[item('Frost','keiko'),item('Keikō North','','Pages'),item('MāKeiko'),
  item('Dr. ＫＥＩＫＯ Reed'),item('Keiko'),item('Ana','Blue red'),item('Bea','blue red')];
const update=openPalette(data);
type('keiko');assert.deepEqual(labels(),['Keiko','MāKeiko','Dr. ＫＥＩＫＯ Reed','Frost','Keikō North']);
type('reed dr');assert.deepEqual(labels(),['Dr. ＫＥＩＫＯ Reed']);
type('red blu');assert.deepEqual(labels(),['Bea']);
data[5].keywords='blue red';data[6].keywords='red berry';data[6].group='blue';update(data);
assert.deepEqual(labels(),['Ana','Bea']);
data[6].group='Blue';data[5].label='Edited';update(data);
assert.deepEqual(labels(),['Edited']);
type('edi');assert.deepEqual(labels(),['Edited']);
type('keiko');data[0].keywords='other';update(data);assert.ok(!labels().includes('Frost'));
data[0].group='Kei-ko';update(data);assert.ok(labels().includes('Frost'));
data[0].group='Other';update(data);assert.ok(!labels().includes('Frost'));
type('!');update([item('!'),item('X!'),item('X','!'),item('X')]);
assert.deepEqual(labels(),['!','X!','X']);
const many=Array.from({length:60},(_,i)=>item('Hit '+i,'','Group '+Math.floor(i/10)));
update(many);type('hit');
assert.deepEqual(labels(),many.filter((_,i)=>i%10<8).slice(0,40).map(x=>x.label));
type('');assert.deepEqual(labels(),many.slice(0,40).map(x=>x.label));
""")


def test_same_rows_run_fresh_actions_after_retry_and_ignore_late_answers(client_modules):
    run(client_modules, PALETTE + r"""
globalThis.setTimeout=window.setTimeout;globalThis.clearTimeout=window.clearTimeout;
const calls=[],ran=[],duplicates=id=>[1,2].map(n=>item('Same','alias','People',()=>ran.push(id+n)));
const opener=dom.button('Open',()=>{});main.append(opener);opener.focus();
const slow=hold(),pending=hold();
openPalette(duplicates(0),q=>{
  calls.push(q);
  if(calls.length===1)return slow.promise;
  if(calls.length===2)return Promise.reject(Error('dropped'));
  return Promise.resolve(duplicates(10));
});
type('a');type('al');assert.deepEqual(calls,[]);await tick(150);
assert.deepEqual(calls,['al']);assert.equal(dialog().querySelector('ul').getAttribute('aria-busy'),'true');
type('alias');key('ArrowDown');const second=rows()[1];await tick(150);
const retrySearch=dialog().querySelector('button');assert.equal(retrySearch.textContent,'Retry search');
retrySearch.click();await tick(150);assert.deepEqual(calls,['al','alias','alias']);
slow.send([]);await settle();
assert.equal(document.activeElement,input());assert.equal(rows()[1],second);
assert.equal(input().getAttribute('aria-activedescendant'),second.id);
key('Enter');assert.deepEqual(ran,[12]);assert.equal(document.activeElement,opener);
openPalette(duplicates(20),()=>pending.promise);type('alias');await tick(150);
openPalette([item('Current')]);pending.send(duplicates(30));await settle();
assert.deepEqual(labels(),['Current']);
""")


def test_dismissed_menu_releases_actions_even_while_a_reply_is_pending(client_modules):
    run(client_modules, PALETTE + r"""
globalThis.setTimeout=window.setTimeout;globalThis.clearTimeout=window.clearTimeout;
const late=hold();
const open=()=>{
  const action=item('Sample');
  const update=openPalette([action],()=>late.promise);
  type('sample');
  return {ref:new WeakRef(action),update};
};
for(const dismiss of [()=>key('Escape'),()=>openPalette([])]){
  const {ref,update}=open();
  await tick(150);
  assert.ok(ref.deref());
  dismiss();
  await settle();gc();
  assert.equal(ref.deref(),undefined);
  update([item('Ignored')]);
}
late.send([]);await settle();
""")
