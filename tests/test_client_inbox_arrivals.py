"""Exercise live Inbox arrival reads with controlled replies to the compiled handler."""
from .test_client_app_fragments import node, tab_alert_script

FULL = '/api/notifications'
FIRST = FULL + '?limit=1'


def test_single_inbox_rise_reads_one_row_only_when_sufficient(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
document.hidden=false;
let view='home',total=2,rows=[];
const paths=[],toasts=[],runShown=()=>false,notify=title=>toasts.push(title);
const freshBackground=async path=>{
  paths.push(path);
  const limit=Number(new URL(path,location.origin).searchParams.get('limit'))||100;
  return {notifications:rows.slice(0,limit),unread_total:total,
          has_more:rows.length>limit};
};
const note=id=>({id,title:id}),old=note('old'),results={};
async function check(key,items,count=2,pulse=2,baseline=1){
  paths.length=toasts.length=0;
  rows=items;total=count;
  n.setInboxBaseline(inboxAlerts,baseline);
  await inboxPulse(pulse,false);
  results[key]=[paths.slice(),toasts.slice(),seenUnread,inboxAlerts.toasted];
}
await check('single',[note('a'),old]);
await check('announced',[note('a'),note('b'),old]);
await check('read',[{...note('read'),read_at:'today'},note('c'),old]);
await check('ack',[{...note('ack'),acknowledged_at:'today'},note('d'),old]);
await check('ahead',[note('f'),note('e'),old],3);
await check('empty',[{...old,read_at:'today'},{...note('other'),read_at:'today'}],0);
await check('noMore',[note('a')],1,1,0);
await check('burst',[note('h'),note('g'),old],3,3);
view='inbox';
await check('inbox',[note('i'),old]);
console.log(JSON.stringify(results));""")
    assert got == {
        'single': [[FIRST], ['a'], 2, 2],
        'announced': [[FIRST, FULL], ['b'], 2, 2],
        'read': [[FIRST, FULL], ['c'], 2, 2],
        'ack': [[FIRST, FULL], ['d'], 2, 2],
        'ahead': [[FIRST, FULL], ['e', 'f'], 3, 3],
        'empty': [[FIRST], [], 2, 1],
        'noMore': [[FIRST], [], 1, 1],
        'burst': [[FULL], ['g', 'h'], 3, 3],
        'inbox': [[FULL], [], 2, 2],
    }


def test_inbox_prefix_retries_failures_and_discards_superseded_reads(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
document.hidden=false;
const view='home',toasts=[],runShown=()=>false,notify=title=>toasts.push(title);
const paths=[],pending=[];
const freshBackground=path=>{
  paths.push(path);
  const read=Promise.withResolvers();
  pending.push(read);
  return read.promise;
};
const page=(unread_total,...ids)=>({
  unread_total,notifications:ids.map(id=>({id,title:id})),has_more:true,
});
const state=()=>[seenUnread,inboxAlerts.toasted,
                 [...inboxAlerts.announced],toasts.slice()];
await inboxPulse(0,false);
const first=inboxPulse(1,false);
pending.shift().resolve(page(2,'b'));
await new Promise(resolve=>setImmediate(resolve));
const waiting=state();
if(!pending.length)throw new Error('Missing full read after server count advanced');
pending.shift().reject(new Error('dropped'));
const error=await first.catch(e=>e.message),failed=state();
const retry=inboxPulse(1,false),newer=inboxPulse(2,false);
pending.pop().resolve(page(2,'b','a'));
await newer;
pending.shift().resolve(page(3,'c'));
await retry;
const delivered=state();
const stale=inboxPulse(3,false);
await inboxPulse(0,false);
pending.shift().resolve(page(4,'d'));
await stale;
const delayed=inboxPulse(1,false);
pending.shift().resolve(page(2,'e'));
await new Promise(resolve=>setImmediate(resolve));
await inboxPulse(0,false);
pending.shift().resolve(page(2,'e','d'));
await delayed;
const changed=inboxPulse(1,false);
session++;
pending.shift().resolve(page(2,'f'));
await changed;
console.log(JSON.stringify({waiting,error,failed,delivered,paths,toasts}));""")
    assert got == {
        'waiting': [1, 0, [], []], 'error': 'dropped', 'failed': [0, 0, [], []],
        'delivered': [2, 2, ['b', 'a'], ['a', 'b']],
        'paths': [FIRST, FULL, FIRST, FULL, FIRST, FIRST, FULL, FIRST],
        'toasts': ['a', 'b'],
    }
