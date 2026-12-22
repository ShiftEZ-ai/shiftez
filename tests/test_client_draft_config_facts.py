"""This rota's configuration (issues 195, 2340): "Differs from the department" and "Department changed" are two facts,
each read on its own, including a kept item after the department's next change. In Node: no browser."""
import json
import subprocess

import pytest

from tests.test_client_read_recovery import run

FACTS = ('differs_from_default', 'default_changed', 'kept', 'own_edit')


def row(*true):
    return {fact: fact in true for fact in FACTS}


def node(client_modules, body):
    script = ("const {pathToFileURL}=await import('node:url');"
              f"const m=await import(pathToFileURL({json.dumps(str(client_modules))}+'/draft_config.js').href);" + body)
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def read(client_modules, rows):
    return node(client_modules, f"const rows={json.dumps(rows)};"
                "console.log(JSON.stringify({default_filter:m.DEFAULT_FILTER,unanswered:m.unanswered(rows),"
                "rows:rows.map(i=>({facts:m.rowFacts(i).map(f=>f.label),shown:m.matches(i,m.DEFAULT_FILTER),"
                "all:m.matches(i,[]),...m.rowActions(i)}))}));")


def test_a_kept_item_says_department_changed_again_after_the_next_change(client_modules):
    # The server's facts for one item as the department changes it, the planner keeps it, and it changes again.
    steps = {'changed': row('differs_from_default', 'default_changed'),
             'kept': row('differs_from_default', 'kept'),
             'changed again': row('differs_from_default', 'default_changed')}
    out = read(client_modules, list(steps.values()))
    changed, kept, again = out['rows']
    assert changed == {'facts': ['Department changed', 'Differs from the department'], 'shown': True, 'all': True,
                       'keep': True, 'useDefault': True}, out
    # Kept answers the change but the value still differs: no Keep, still Use default, out of the default view.
    assert kept == {'facts': ['Differs from the department', 'Kept'], 'shown': False, 'all': True,
                    'keep': False, 'useDefault': True}, out
    assert again == changed, out
    assert out['unanswered'] == 2, out


def test_differs_and_department_changed_are_read_independently(client_modules):
    cases = {
        # This rota's own value; the department has not moved.
        'own edit': row('own_edit', 'differs_from_default'),
        # The department moved to the value this rota already holds.
        'same change in both': row('own_edit', 'default_changed'),
        # Both moved, to different values.
        'conflict': row('own_edit', 'default_changed', 'differs_from_default'),
        # After Use default: nothing to say.
        'matches': row(),
    }
    out = read(client_modules, list(cases.values()))
    own, same, conflict, matches = out['rows']
    assert own['facts'] == ['Changed in this rota', 'Differs from the department'], out
    assert (own['keep'], own['useDefault']) == (False, True), out
    assert same['facts'] == ['Department changed', 'Changed in this rota'], out
    assert (same['keep'], same['useDefault']) == (True, False), out
    assert conflict['facts'] == ['Department changed', 'Changed in this rota', 'Differs from the department'], out
    assert matches == {'facts': [], 'shown': False, 'all': True, 'keep': False, 'useDefault': False}, out
    assert out['unanswered'] == 2, out
    assert out['default_filter'] == ['own_edit', 'default_changed'], out


def test_a_stale_refusal_asks_for_a_new_review_and_nothing_else_does(client_modules):
    codes = ['STALE_REVISION', 'STALE_BASELINE', 'SAFETY_RULE', 'INPUT_ITEM_MISSING', 'REASON_REQUIRED', None]
    out = node(client_modules, f"console.log(JSON.stringify({json.dumps(codes)}.map(m.mustReviewAgain)));")
    assert out == [True, True, False, False, False, False], out


def test_empty_list_distinguishes_kept_values_from_matching_and_filtered_values(client_modules):
    cases = [
        ([], 0, 0, True),
        ([row()], 0, 0, True),
        ([row('kept', 'differs_from_default')], 0, 0, True),
        ([row('default_changed')], 0, 0, False),  # search hides an unanswered change
        ([row('default_changed')], 0, 1, True),   # rules have their own group
        ([row('kept', 'differs_from_default')], 1, 0, False),  # Show all
        ([], 0, 0, True, True),  # a fresh full capture: nothing listed, all captured items match
    ]
    out = node(client_modules, f"console.log(JSON.stringify({json.dumps(cases)}.map(c=>m.emptyMessage(...c))));")
    assert out == ['No configuration items were captured.', 'Everything matches the department.',
                   'Nothing left to answer.', 'No items match this search or filter.', '', '',
                   'Everything matches the department.']


def test_keep_then_a_new_default_equal_to_the_draft_needs_an_answer_but_no_reset(client_modules):
    steps = [row('default_changed', 'differs_from_default'), row('kept', 'differs_from_default'),
             row('default_changed')]
    out = node(client_modules, f"const steps={json.dumps(steps)};" + """
        console.log(JSON.stringify(steps.map(i=>{
          const shown=Number(m.matches(i,m.DEFAULT_FILTER));
          return [m.unanswered([i]),m.emptyMessage([i],shown,0,true),m.rowFacts(i).map(f=>f.label),m.rowActions(i)];
        })));
    """)
    assert out == [
        [1, '', ['Department changed', 'Differs from the department'], {'keep': True, 'useDefault': True}],
        [0, 'Nothing left to answer.', ['Differs from the department', 'Kept'], {'keep': False, 'useDefault': True}],
        [1, '', ['Department changed'], {'keep': True, 'useDefault': False}],
    ]


def test_stale_choices_and_unlisted_rule_refusals_are_explained_above_the_new_list(client_modules):
    out = node(client_modules, """
        const notice=(code,details,attempted=['item'])=>m.reviewNotice({code,message:'Review again',details},
                                                                       ['item','other'],attempted);
        const field=[{field:'other'}];
        console.log(JSON.stringify([notice('STALE_BASELINE',field),notice('STALE_REVISION',{}),
          notice('SAFETY_RULE',[{field:'rule'}],['rule']),notice('SAFETY_RULE',field),
          notice('SAFETY_RULE',undefined),notice('REASON_REQUIRED',field)]));
    """)
    panel = {'text': 'Review again', 'rows': []}
    assert out == [panel, panel, panel, {**panel, 'rows': ['other']}, {**panel, 'rows': ['item']}, None]


@pytest.mark.parametrize('kind', ['workspace.input.keep', 'workspace.input.use_default', 'workspace.input.use_all_defaults'])
def test_the_panel_says_the_servers_words_without_its_details_or_a_resend(client_modules, kind):
    # The server's sentences for these commands are fixed: they name no session, person or reason.
    # The item ids beside a 409 stay unsaid; a 422 still says what to correct.
    run(client_modules, f"const kind='{kind}';" + r"""
const {setTimeout:pause}=await import('node:timers/promises');
const until=async ready=>{for(let i=0;i<1000&&!ready();i++)await pause(5);await settle();};
const {draftConfigPanel}=await mod('draft_config_panel.js');
const label={'workspace.input.keep':'Keep','workspace.input.use_default':'Use default','workspace.input.use_all_defaults':'Use all defaults'}[kind];
const item={item:'categories.c1',family:'categories',groups:['duties'],name:'Synthetic rank',captured:{name:'A'},draft:{name:'A'},
  department:{name:'B'},safety:false,department_binds:false,comparison_hash:'row',differs_from_default:true,default_changed:true,kept:false,own_edit:false};
const read={workspace_id:'w1',revision:4,read_only:false,baseline_hash:'base',comparison_hash:'all',items:[item],
  groups:{duties:{total:1,changed:1,default_changed:1,comparison_hash:'group'}}};
const press=(root,text)=>{const b=root.querySelectorAll('button').find(b=>b.textContent.trim()===text);assert.ok(b,text+': '+root.textContent);return b;};
globalThis.CSS??={escape:String};
const writes=[];
for(const [status,code,message,details] of [
  [404,'NOT_FOUND','Record not found',undefined],
  [409,'INPUT_ITEM_MISSING',"This item is not in this draft's capture",{items:['Private item 73']}],
  [409,'INPUT_PARENT_REQUIRED','This draft does not hold the tag yet; use the department value for the tag as well',{items:['Private item 73']}],
  [409,'SAFETY_RULE','A safety item cannot use a retired or looser department value here',{items:['Private item 73']}],
  [422,'INVALID_INPUT_ITEM','Choose a captured configuration item',[{field:'',message:'Choose each item once'}]],
]){
  globalThis.fetch=async(path,opts)=>{
    assert.equal(path,'/api/commands');writes.push(JSON.parse(opts.body));
    return new Response(JSON.stringify({error:{code,message,details}}),{status,headers:{'content-type':'application/json'}});
  };
  const open=again=>draftConfigPanel({id:'w1'},{read:async()=>read,rules:()=>{},changed:async()=>open(true),
    command:(k,payload,revision)=>api.command(k,payload,'w1',revision)},again);
  open(false);
  const panel=()=>document.querySelector('.cfg-panel');
  await until(()=>panel()?.querySelector('.cfg-table'));
  panel().setAttribute('data-draft-config','w1');  // this DOM keeps dataset apart from attributes
  press(panel(),label).click();await settle();
  const reason=document.querySelector('.cfg-reason');
  if(reason){reason.querySelector('input').value='Reviewed values';reason.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));}
  await until(()=>body.textContent.includes(message));
  assert.ok(body.textContent.includes(message),code+': '+body.textContent);
  if(status===422)assert.ok(body.textContent.includes('Choose each item once'),body.textContent);  // what to correct
  assert.doesNotMatch(body.textContent,/Private|73|Retry|Try again/,code);
  await tick(900);await settle();
  assert.deepEqual(writes.splice(0).map(q=>q.kind),[kind],code);
  body.querySelectorAll('.toast').forEach(t=>t.remove());
}
""")
