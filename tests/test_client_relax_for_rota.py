"""Allow for this rota (rule_catalogue.ts numberFields): the number the server takes, from the compiled client in Node."""
from .test_client_read_recovery import run


def test_a_number_relaxed_for_one_rota_says_what_holds_and_is_never_none(client_modules):
    run(client_modules, r"""
const {numberFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit'),e={...entry,numbers:{min:entry.numbers.min,max:entry.numbers.max}};
const draw=rota=>{const w={id:'l1',numbers:{min:{value:10,level:'mandatory'},max:{value:40,level:'mandatory'}}},read=[];
  const {node}=numberFields(e,w,true,read,undefined,()=>'',undefined,undefined,!rota,rota);main.replaceChildren(node);
  const inputs=node.querySelectorAll('input').filter(n=>n.getAttribute('type')==='number');
  return {w,read:()=>read.forEach(r=>r()),min:inputs[0],max:inputs[1],none:node.querySelectorAll('.rc-none').map(n=>n.textContent),text:node.textContent};};
const needed=n=>n.required===true||n.hasAttribute('required');
const rule=draw(undefined);
assert.deepEqual(rule.none,['No minimum','No limit']);assert.ok(!needed(rule.max));assert.ok(!rule.text.includes('Now '));
const rota=draw({policy_id:'p1',mode:'set',line_id:'l0',number:'max',amount:40});
assert.deepEqual(rota.none,[]);assert.ok(needed(rota.max)&&!needed(rota.min));
assert.match(rota.text,/Now \D*40/);
rota.max.value='45';rota.read();assert.equal(rota.w.numbers.max.value,45);assert.equal(rota.w.numbers.min.value,10);
""")


def test_a_maximum_alone_relaxed_for_one_rota_has_no_no_limit_choice(client_modules):
    """A maximum-only blocker still needs the rota adjustment number, so its field cannot be cleared to No limit."""
    run(client_modules, r"""
const {numberFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const w={id:'l1',numbers:{max:{value:40,level:'mandatory'}}},read=[];
const {node}=numberFields({...entry,numbers:{max:entry.numbers.max}},w,true,read,undefined,()=>'',undefined,undefined,false,
  {policy_id:'p1',mode:'set',line_id:'l0',number:'max',amount:40});
const max=node.querySelector('input[type="number"]');
assert.ok(max.required||max.hasAttribute('required'));
assert.equal(node.querySelectorAll('.rc-none').length,0);
assert.match(node.textContent,/Now \D*40/);
""")


def test_the_window_for_one_rota_opens_with_what_the_line_counts(client_modules):
    """Measure and Period are required choices: filled from the line the server sends, nothing is left to choose."""
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const node=countFields(entry,{id:'l1',numbers:{max:{value:40}},measure:'scheduled_hours',period:{kind:'calendar_week'}},true,[]);
assert.deepEqual(node.querySelectorAll('select').slice(0,2).map(n=>n.value),['scheduled_hours','calendar_week']);
""")


def test_a_reader_sees_counting_dates_only_where_the_line_has_some(client_modules):
    """An empty date shows its example, and in a line that cannot be edited that reads like the date itself."""
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const shown=(editable,dates)=>{const box=document.createElement('div');
  box.append(countFields(entry,{id:'l1',numbers:{max:{value:40}},measure:'scheduled_hours',period:{kind:'calendar_week',...dates}},editable,[]));
  const n=box.querySelectorAll('input').find(x=>x.getAttribute('placeholder')&&!['number','search'].includes(x.getAttribute('type')));
  assert.ok(n,'a date field is drawn');
  return n.closest('[hidden]')?null:box.querySelectorAll('input').filter(x=>x.getAttribute('type')!=='number'&&!x.closest('[hidden]')).map(x=>x.value?'':x.getAttribute('placeholder')).filter(Boolean);};
assert.equal(shown(true,{})[0].startsWith('e.g.'),true);
assert.equal(shown(false,{}),null);
assert.deepEqual(shown(false,{starts_on:'2030-01-06'}),['Ongoing']);
assert.deepEqual(shown(false,{ends_on:'2030-02-02'}),['From the start']);
""")


def test_a_line_replaced_by_many_names_the_first_and_counts_the_rest(client_modules):
    run(client_modules, r"""
const {winnersSaid}=await mod('rules_tree.js'),lines=n=>Array.from({length:n},(_,i)=>'line '+(i+2));
assert.deepEqual([0,1,2,3,4,99].map(n=>winnersSaid(lines(n))),['more specific lines','line 2','line 2 and line 3',
  'line 2 and line 3 and line 4','line 2, line 3 and 2 more','line 2, line 3 and 97 more']);
""")


def test_adjustment_row_effect_renders_servers_verdict_without_client_rules(client_modules):
    """#4935: effectWords, rowEffectText, effectRows, and adjustmentEffect reflect the server's row_effect verbatim."""
    run(client_modules, r"""
const {effectWords,rowEffectText,adjustmentEffect}=await mod('rule_check_api.js');
const {effectRows}=await mod('rule_catalogue.js');

// 1. A number that clears the row: ok badge, no warning notice.
const clears={workspace_id:'w1',name:'Oct week',status:'ready',clears:1,adds:0,effect:'clears',
  row_effect:{status:'clears_row',clears_row:true,can_clear_with_number:true,message:null,next_step:null}};
assert.deepEqual(effectWords(clears),{text:'Clears 1 problem',tone:'ok'});
assert.equal(rowEffectText(clears.row_effect),null);

// 2. A number that does not clear the row (even when observed_effect reports clears:1, adds:1 from changed limit).
const stays={workspace_id:'w1',name:'Oct week',status:'ready',clears:1,adds:1,effect:'adds',
  row_effect:{status:'does_not_clear_row',clears_row:false,can_clear_with_number:true,
    message:'This number would not clear the row it was opened from.',next_step:null}};
assert.deepEqual(effectWords(stays),{text:'Would not clear this row',tone:'warn'});
assert.equal(rowEffectText(stays.row_effect),'This number would not clear the row it was opened from.');
const [staysRow]=effectRows([stays]);
assert.ok(!staysRow.textContent.includes('Clears 1 problem'),staysRow.textContent);
assert.ok(staysRow.textContent.includes('Would not clear this row'),staysRow.textContent);

// Multiple drafts with the same unchecked state share one concise row. The single Check
// action beside the section remains the only action needed to start them.
const compact=effectRows([
  {workspace_id:'w1',name:'Week one',status:'not_checked'},
  {workspace_id:'w2',name:'Week two',status:'not_checked'},
]);
assert.equal(compact.length,1);
assert.match(compact[0].textContent,/2 drafts not checked/);

// 3. A row no number can clear (e.g. work outside the rota): renders exact server message and next step.
const noNum={workspace_id:'w1',name:'Oct week',status:'ready',clears:0,adds:0,effect:'no_change',
  row_effect:{status:'no_number_clears_row',clears_row:false,can_clear_with_number:false,
    message:'No number can clear the row it was opened from.',
    next_step:'It comes from work recorded outside this rota — update or retract that external commitment under People.'}};
assert.deepEqual(effectWords(noNum),{text:'No number clears this row',tone:'warn'});
assert.equal(rowEffectText(noNum.row_effect),
  'No number can clear the row it was opened from. It comes from work recorded outside this rota — update or retract that external commitment under People.');

// 4. adjustmentEffect forwards cause_id and finding_keys and preserves server row_effect verbatim.
let sentBody=null;
const origFetch=globalThis.fetch;
globalThis.fetch=async(_url,init)=>{sentBody=JSON.parse(init.body);
  return new Response(JSON.stringify({revision:3,
    effect:{status:'ready',clears:0,adds:0,effect:'no_change',summary:'No change'},
    row_effect:noNum.row_effect}),{status:200,headers:{'content-type':'application/json'}});};
try{
  const [row]=await adjustmentEffect('w1','Oct week',3,{policy_id:'p1',mode:'set',line_id:'l1',number:'max',person_id:'u1'},
    100,'Effect preview',{cause_id:'c1',finding_keys:['k1']});
  assert.equal(sentBody.cause_id,'c1');
  assert.deepEqual(sentBody.finding_keys,['k1']);
  assert.deepEqual(row.row_effect,noNum.row_effect);
}finally{globalThis.fetch=origFetch;}
""")
