"""Exercise the compiled proposal dialog via the selection callbacks it hands to the two tables."""
from .test_client_app_fragments import cut, node
from .test_client_bidi import DOM_GLOBALS


def review(client_modules, exercise):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    selection = cut(source, r'\n\s*(const additions = r\.additions .*?total = additions\.length \+ removals\.length;.*?)'
                            r'\n\s*if \(r\.optimality_boundary\)')
    return node(DOM_GLOBALS + r"""
const el=tag=>new N(tag), button=(label,click)=>Object.assign(el('button'),{textContent:label,click});
const editable=true, result={id:'job',workspace_id:'draft'}, rota={workspace:{revision:7}};
const noop=()=>{}, close=noop, onClose=noop, refresh=noop, runFacts=noop, draftFindingsThen=noop;
const rechecked=()=>false, allocationQualityHeld=rechecked, nothingApplied=rechecked, applyNeedsReview=rechecked;
const working=label=>label, note=label=>label, reviewedIdentity=()=>({reviewed_identity:'reviewed'});
let proposal, sent, applied=null, reply;
const request=(_,init)=>new Promise(resolve=>{sent=JSON.parse(init.body);reply=resolve;});
const sendGenerationApply=async(_,pick)=>{applied=pick;};
function openReview(r){
  const body=el('div'), details=el('details'), tables={};
  const dataTable=spec=>{tables[spec.id]=spec.selection;return {root:el('table')};};
  let chosen;
  const laterDraftCheck=(_,__,pick)=>{chosen=pick;return {root:el('div'),clear:()=>pick()};};
""" + selection + r"""
  if(!body.children.length)return null;
  const [hint,actions,status]=body.children.slice(-4);
  const [preview,all,apply]=actions.children;
  const edit=(table,key,on)=>{
    const {set,changed}=tables['schedule-'+table];
    if(on)set.add(key);else set.delete(key);
    changed();
  };
  return {add:(i,on)=>edit('additions',String(i),on),remove:(i,on)=>edit('removals','r'+i,on),
    state:()=>[apply?.textContent,apply?.disabled,preview.disabled,hint.hidden,hint.textContent,chosen()],
    chosen,preview,apply,all,status};
}
""" + exercise)


def test_each_matching_removal_is_required_and_reselection_preserves_payload_order(client_modules):
    got = review(client_modules, r"""
// The first two additions collide if joined with ':'. The third differs from a removal only by ID type.
const d=openReview({
  additions:[['a:b','c'],['a','b:c'],[1,'p'],['a:b','c']].map(([shift_id,person_id])=>({shift_id,participant:{person_id}})),
  removals:[['a:b','c'],['1','p'],['a:b','c']].map(([shift_id,person_id])=>({shift_id,person_id}))
});
const all=d.chosen()===undefined;
d.remove(0,false);
const missingFirst=d.state();
d.remove(0,true);d.remove(2,false);
const missingLast=d.state();
d.add(0,false);
const stillBlocked=d.chosen()===null;
d.add(3,false);d.remove(1,false);
const valid=d.state();
d.add(1,false);d.add(2,false);d.remove(0,false);
const empty=d.state();
d.add(1,true);d.add(2,true);d.remove(2,true);d.remove(0,true);d.add(0,true);
const later=d.chosen(),pending=d.preview.click();
d.add(0,false);
reply({validation_current:false});
await pending;
const cleared=d.status.childNodes.length===0;
d.add(0,true);
await d.apply.click();
console.log(JSON.stringify({all,missingFirst,missingLast,stillBlocked,valid,later,sent,cleared,applied,empty}));
""")
    assert got['all'] and got['stillBlocked'] and got['cleared']
    assert got['missingFirst'] == got['missingLast'] == [
        'Apply chosen (6 of 7)', True, True, False,
        'Select the matching replacement removal too, or deselect its new assignment.', None]
    assert got['valid'] == ['Apply chosen (3 of 7)', False, False, True, '',
                            {'addition_indexes': [1, 2], 'removal_indexes': [0]}]
    assert got['later'] == got['applied'] == {'addition_indexes': [1, 2, 0], 'removal_indexes': [2, 0]}
    assert got['sent'] == {'workspace_id': 'draft', 'job_id': 'job', 'reason': 'Preview chosen suggestions',
                           'reviewed_identity': 'reviewed', **got['later']}
    assert got['empty'] == ['Apply chosen (0 of 7)', True, True, True, '', None]


def test_empty_and_single_sided_proposals(client_modules):
    got = review(client_modules, r"""
const adds=openReview({additions:[{shift_id:'s',participant:{person_id:'p'}}]});
const removes=openReview({removals:[{shift_id:'s',person_id:'p'}]});
const full=[adds,removes].map(d=>[d.chosen()===undefined,d.preview.disabled,d.all.textContent]);
await removes.all.click();
adds.add(0,false);removes.remove(0,false);
console.log(JSON.stringify({none:openReview({}),full,implicit:applied===undefined,empty:[adds.state(),removes.state()]}));
""")
    assert got['none'] is None
    assert got['full'] == [[True, False, 'Apply the change']] * 2
    assert got['implicit']
    assert got['empty'] == [[None, None, True, True, '', None]] * 2


def test_review_reads_removal_ids_linearly_at_setup_and_never_rescans_on_edits(client_modules):
    got = review(client_modules, r"""
let reads=0;
const n=300, rows=Array.from({length:n},(_,i)=>i);
const d=openReview({
  additions:rows.map(i=>({shift_id:'s',participant:{person_id:i}})),
  removals:rows.map(i=>({shift_id:'s',get person_id(){reads++;return n-i-1;}}))
});
const setup=reads;
d.add(0,false);d.remove(n-1,false);
const valid=d.chosen();
d.remove(0,false);
const blocked=d.chosen()===null;
d.add(n-1,false);
console.log(JSON.stringify({n,setup,valid,blocked,restored:d.chosen(),edits:reads-setup}));
""")
    n = got['n']
    assert got['valid'] == {'addition_indexes': list(range(1, n)), 'removal_indexes': list(range(n - 1))}
    assert got['blocked']
    assert got['restored'] == {'addition_indexes': list(range(1, n - 1)), 'removal_indexes': list(range(1, n - 1))}
    # Includes copying each removal into the table. Count real field accesses, independent of machine speed.
    assert n <= got['setup'] <= 3 * n
    assert got['edits'] == 0
