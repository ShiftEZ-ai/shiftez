"""rota_visit.ts: what was asked for during one reader's visit to a rota ends with it (the real compiled modules in Node)."""
import json
import subprocess


def node(client_modules, body):
    script = f"const at=n=>import({json.dumps(client_modules.as_uri())}+'/'+n);{body}"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_an_ended_visit_sends_nothing_and_a_late_reply_or_refusal_is_a_left_page(client_modules):
    got = node(client_modules, r"""
const {rotaVisit,endRotaVisit,within}=await at('rota_visit.js'),{sessionChanged}=await at('api.js');
let sent=0,answer=[];const call=within(rotaVisit(),x=>{sent++;return new Promise((ok,no)=>answer.push({ok,no,x}));});
const outcome=p=>p.then(v=>['reply',v],e=>['error',sessionChanged(e),e.code||e.message]);
const first=outcome(call(1));answer[0].ok('drawn');
const refused=outcome(call(2));answer[1].no(new Error('Refused'));
const during=[await first,await refused];
const late=outcome(call(3)),lateRefusal=outcome(call(4));
const old=rotaVisit();let ended=0;old.addEventListener('abort',()=>ended++);
endRotaVisit();answer[2].ok('too late');answer[3].no(new Error('Refused'));
const after=[await late,await lateRefusal,await outcome(call(5))];
const next=within(rotaVisit(),async()=>'new visit');
console.log(JSON.stringify({during,after,sent,ended,fresh:!rotaVisit().aborted,next:await next()}));process.exit(0);""")
    assert got['during'] == [['reply', 'drawn'], ['error', False, 'Refused']]
    assert got['after'] == [['error', True, 'PAGE_LEFT']] * 3
    assert (got['sent'], got['ended'], got['fresh'], got['next']) == (4, 1, True, 'new visit')


def test_a_sign_out_ends_the_visit(client_modules):
    assert node(client_modules, r"""
const {rotaVisit}=await at('rota_visit.js'),{clearSessionState}=await at('api.js');
globalThis.window={clearTimeout(){},dispatchEvent(){},addEventListener(){}};globalThis.sessionStorage={getItem(){},setItem(){},removeItem(){}};
const was=rotaVisit();clearSessionState();console.log(JSON.stringify([was.aborted,rotaVisit().aborted]));process.exit(0);""") == [True, False]


def test_a_change_list_read_for_an_ended_visit_is_never_kept(client_modules):
    """The list is asked for, the visit ends, the reply lands: nothing is drawn, and the next visit reads its own."""
    got = node(client_modules, r"""
const waiting=[];let reads=0;
globalThis.fetch=path=>{reads++;return new Promise(ok=>waiting.push(()=>ok(new Response(JSON.stringify({workspace:null,
  changes:[{id:'c1',status:'draft',kind:'cancel',shift_id:'s1'}],urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'Content-Type':'application/json'}}))));};
const m=await at('published_changes.js'),{endRotaVisit}=await at('rota_visit.js');
const settle=async()=>{for(let i=0;i<30;i++)await new Promise(r=>setImmediate(r));};
let drawn=0;m.loadChanges(['pub'],()=>drawn++);await settle();
endRotaVisit();m.forgetAllChanges();waiting.splice(0).forEach(f=>f());await settle();
const row=[{shift_id:'s1',status:'gap'}],stale=m.stagedCoverage({coverage:row}).coverage[0].status,late=drawn;
m.loadChanges(['pub'],()=>drawn++);await settle();waiting.splice(0).forEach(f=>f());await settle();
console.log(JSON.stringify({late,stale,drawn,reads,now:m.stagedCoverage({coverage:row}).coverage[0].status}));process.exit(0);""")
    assert (got['late'], got['stale']) == (0, 'gap')
    assert (got['drawn'], got['reads'], got['now']) == (1, 2, 'cancelled')
