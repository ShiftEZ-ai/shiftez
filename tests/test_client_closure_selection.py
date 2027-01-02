"""Selection in the away-session panel respects closure policy even for duties with no staffing minimum."""
import pytest

from .test_client_read_recovery import run


PANEL = r"""
const {closureProposalPanel}=await mod('closure_proposal.js');
const session={start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',
  service_ids:[],assignment_type_id:'ty1',location_id:'loc1',away:[],required_by:[],selected:false};
const denied={...session,shift_id:'blocked',closure_allowed:false,closure_policy_name:'Protected clinic'};
const required={...session,shift_id:'required',closure_allowed:true,
  required_by:[{kind:'cover',name:'Day cover',minimum:1,pooled:false}]};
const writes=[];
const open=async(sessions,extra={})=>{
  globalThis.fetch=async(path,opts)=>{
    if(opts.method!=='POST')return json({ends_on:'2026-10-10',sessions,...extra});
    writes.push(JSON.parse(opts.body));
    return json({workspace:{id:'w1',revision:8}});
  };
  closureProposalPanel(ctx,{id:'w1',revision:7,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-10'},()=>null);
  await settle();
};
const box=id=>body.querySelector('[aria-describedby="close-away-'+id+'"]');
const all=()=>body.querySelectorAll('input').find(b=>b.getAttribute('aria-label')?.startsWith('Select all'));
const primary=()=>body.querySelector('.bulk-foot').querySelector('button.primary');
const setChecked=async(b,checked)=>{b.checked=checked;b.dispatchEvent(new Event('change',{bubbles:true}));await settle();};
"""


def _run(client_modules, *parts):
    run(client_modules, "\n".join((PANEL, *parts)))


@pytest.mark.parametrize('mandatory', [0, 10])
def test_no_ready_sessions_when_only_policy_denials_and_requirements_remain(client_modules, mandatory):
    _run(client_modules, f"const mandatory={mandatory};", r"""
const protectedRows=Array.from({length:10},(_,i)=>({...denied,shift_id:'blocked'+i}));
await open([...protectedRows,...Array.from({length:mandatory},(_,i)=>({...required,shift_id:'required'+i}))],
  {reopen_shift_ids:['reopen'],closure_review_shift_ids:['review']});
assert.equal(primary().textContent,'Close 0 sessions');
if(all())await setChecked(all(),true);
assert.equal(primary().textContent,'Close 0 sessions');
assert.ok(primary().disabled);
assert.equal(all(),undefined);
assert.equal(body.querySelector('.bulk-tile.ok').querySelector('strong').textContent,'0');
assert.equal(body.querySelector('.bulk-tile.warn').querySelector('strong').textContent,String(10+mandatory));
assert.match(body.textContent,/Closure disallowed by policy · Protected clinic/);
for(const r of protectedRows)assert.ok(box(r.shift_id).disabled&&!box(r.shift_id).checked);
assert.match(body.textContent,/1 session to reopen/);
assert.match(body.textContent,/Review 1 session on the rota/);
assert.ok(body.querySelectorAll('button').some(b=>b.textContent==='Apply closure policy'&&!b.disabled));
assert.deepEqual(writes,[]);
""")


def test_only_permitted_sessions_join_select_all_or_the_confirmed_close(client_modules):
    _run(client_modules, r"""
await open([{...session,shift_id:'legacy',selected:true},{...denied,selected:true},required,
  {...session,shift_id:'optional',closure_allowed:true}]);
assert.equal(primary().textContent,'Close 1 session');
assert.equal(all().getAttribute('aria-label'),'Select all 2 ready sessions');
assert.ok(all().indeterminate&&box('legacy').checked);
assert.equal(all().getAttribute('aria-checked'),'mixed');
await setChecked(all(),true);
assert.ok(all().checked&&!all().indeterminate&&box('optional').checked);
assert.ok(!box('blocked').checked&&!box('required').checked);
assert.equal(primary().textContent,'Close 2 sessions');
body.querySelector('.bulk-tile.warn').click();
assert.ok(!all()&&box('blocked').disabled&&!box('blocked').checked);
await setChecked(box('blocked'),true);
assert.ok(!box('blocked').checked);
await setChecked(box('required'),true);
assert.match(body.textContent,/Rules apply to 1 selected session. Closing this session removes it from its own cover check/);
body.querySelector('.bulk-tile.ok').click();
assert.ok(all().checked&&!box('blocked'));
await setChecked(all(),false);
assert.equal(primary().textContent,'Close 1 session');
await setChecked(box('optional'),true);
assert.ok(all().indeterminate);
body.querySelector('.bulk-tile.ok').click();
assert.ok(all().indeterminate&&box('required').checked&&!box('blocked').checked);
assert.equal(primary().textContent,'Close 2 sessions');
const close=primary();close.click();close.click();
await until(()=>writes.length);
assert.deepEqual(writes.map(w=>[w.kind,w.payload.action,w.payload.shift_ids.toSorted()]),
  [['shift.action','cancel',['optional','required']]]);
""")
