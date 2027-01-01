"""Run the bell menu and card actions in Node with controlled replies."""
from pathlib import Path
import subprocess

from .test_client_app_fragments import cut
from .test_client_toast_save import FAKE_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def menu(case):
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    alerts = (SRC / 'inbox_alerts.ts').read_text(encoding='utf-8')
    source = '\n'.join([
        cut(dom, r'\n(export function el<.*?\n\})'),
        cut(alerts, r'\n(export const unreadCount=.*?;)\n'),
        cut(app, r'\n(function noteRead\(.*?\})\n'),
        cut(app, r'\n(const ackNote=.*?const acknowledge=.*?;)\n'),
        cut(app, r'\n(function noteItem\(.*?function notificationsMenu\(.*?\n\})'),
        cut(app, r'\n(const NOTE_MENU=.*?;)\n'),
    ])
    script = FAKE_DOM + source + r"""
import assert from 'node:assert/strict';
const FSI='\u2068',TERMS={inbox:'Inbox'};
const icon=()=>null,skeleton=()=>el('div'),observeSize=()=>{};
const noteKindOf=n=>['bell','teal',n.kind],noteTitle=n=>n.title;
const noteMessage=n=>n.message,ago=()=>'Now';
const button=(label,run,kind,attrs={})=>Object.assign(el('button',attrs,label),{run});
const iconButton=(label,glyph,run,attrs)=>button(label,run,'',attrs);
const panel=el('div'),bell=el('button');
const popover=(anchor,build)=>build(panel,()=>panel.remove());
body.append(bell,panel);
let session=1,shown,baseline,unreadShown=0;
const sessionKey=()=>session,sessionChanged=()=>false;
const showUnread=n=>{shown=n;unreadShown++;};
const setUnreadBaseline=n=>baseline=n,loadNavBadges=()=>{};
const errors=[],reportError=e=>errors.push(e),couldntLoad=x=>x;
const reads=[],saves=[],background=path=>{
  assert.equal(path,'/api/notifications?limit='+NOTE_MENU);
  const read=Promise.withResolvers();reads.push(read);return read.promise;
},freshBackground=background;
const command=(kind,payload,id,revision)=>{
  const save={kind,id,revision,...Promise.withResolvers()};
  saves.push(save);return save.promise;
};
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const open=async (notifications,unread_total)=>{
  notificationsMenu(bell);
  reads[0].resolve({notifications,unread_total,total:600});await settle();
};
const card=id=>panel.querySelectorAll('.note-item')
  .find(li=>li.querySelector('strong').textContent===id);
const press=id=>{
  const b=card(id).querySelector('.note-ack,.note-acknowledge');b.focus();
  const result=b.run();
  if(b.classList.contains('note-acknowledge')){b.disabled=true;body.focus();}
  return result;
};
const check=n=>{
  const head=panel.querySelector('.note-pop-head');
  assert.equal(head.querySelector('.muted').textContent,unreadCount(n).label);
  assert.equal(shown,n);assert.equal(baseline,n);assert.ok(panel.isConnected);
  assert.equal(head.querySelectorAll('button').some(b=>!b.hidden),n>0);
};
const at='2026-11-01T08:02:00Z';
const row=(id,extra={})=>({
  id,title:id,message:'Reminder',kind:'announcement',revision:2,
  read_at:null,acknowledged_at:null,acknowledgement_required:true,
  source_kind:'department_content',source_id:'post',...extra});
const ordinary=id=>row(id,{kind:'request',acknowledgement_required:false,
  source_kind:null,source_id:null});
const saved=n=>({...n,revision:n.revision+1,read_at:n.read_at||at,acknowledged_at:at});
const reply=(notification,unread_total)=>({
  notification,notifications:[notification],unread_total,
  ...(notification.source_id?{receipt:{id:'receipt',
    content_id:notification.source_id,read_at:at,
    acknowledged_at:notification.acknowledged_at}}:{})});
""" + case
    result = subprocess.run(['node', '--input-type=module-typescript'], input=script,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_receipt_updates_three_reminders_but_leaves_other_acknowledgements_alone():
    menu(r"""
const a=row('A'),b=row('B'),c=row('C'),other=row('Other',{source_kind:'event'});
await open([a,b,c,other],525);
const untouched=card('Other'),action=press('B');
assert.equal(saves[0].kind,'notification.acknowledge');
saves[0].resolve(reply(saved(b),522));await action;
check(522);assert.ok(card('B').querySelector('[aria-label="Acknowledged"]'));
assert.equal(document.activeElement,card('B').querySelector('.note-main'));
assert.equal(reads.length,2);
reads[1].resolve({notifications:[other,saved(c),saved(a),saved(b)],unread_total:522});
await settle();
for(const id of ['A','B','C'])
  assert.ok(card(id).querySelector('[aria-label="Acknowledged"]'));
assert.equal(card('Other'),untouched);
assert.ok(untouched.querySelector('.note-acknowledge'));
assert.equal(document.activeElement,card('B').querySelector('.note-main'));check(522);
""")


def test_acknowledging_read_reminders_leaves_unread_total_unchanged():
    menu(r"""
const a=row('A',{read_at:at}),b=row('B',{read_at:at});
await open([a,b,ordinary('C')],1);
const action=press('A');saves[0].resolve(reply(saved(a),1));await action;check(1);
reads[1].resolve({notifications:[saved(a),saved(b),ordinary('C')],unread_total:1});
await settle();
assert.ok(card('B').querySelector('[aria-label="Acknowledged"]'));check(1);
""")


def test_reading_a_receipt_does_not_confirm_an_explicit_acknowledgement():
    menu(r"""
const a=row('A',{acknowledgement_required:false});
const b=row('B',{acknowledgement_required:false});
await open([a,b],2);
const action=press('A');
const read=n=>({...n,revision:3,read_at:at,acknowledgement_required:true});
saves[0].resolve(reply(read(a),0));await action;check(0);
reads[1].resolve({notifications:[read(a),read(b)],unread_total:0});await settle();
assert.equal(panel.querySelectorAll('.note-acknowledge').length,2);
assert.equal(saves.length,1);assert.equal(saves[0].kind,'notification.ack');
""")


def test_ordinary_reads_use_returned_row_without_another_get_and_reach_zero():
    menu(r"""
const a=ordinary('A'),b=ordinary('B');await open([a,b],2);
const failed=press('A');saves[0].reject(new Error('Refused'));
await assert.rejects(failed,/Refused/);check(2);
const first=press('A');assert.equal(saves[1].kind,'notification.ack');
saves[1].resolve(reply({...saved(a),message:'Updated'},1));await first;check(1);
assert.equal(card('A').querySelector('.note-msg').textContent,'Updated');
const last=press('B');saves[2].resolve(reply(saved(b),0));await last;check(0);
assert.equal(reads.length,1);assert.equal(panel.querySelectorAll('.note-ack').length,0);
""")


def test_late_sibling_list_cannot_undo_a_newer_save_or_take_focus():
    menu(r"""
const a=row('A'),b=row('B'),c=ordinary('C');await open([a,b,c],3);
const receipt=press('A');saves[0].resolve(reply(saved(a),1));await receipt;
const last=press('C');saves[1].resolve(reply(saved(c),0));await last;check(0);
reads[1].resolve({notifications:[saved(a),saved(b),c],unread_total:1});await settle();
check(0);assert.ok(card('B').querySelector('[aria-label="Acknowledged"]'));
assert.ok(card('C').querySelector('[aria-label="Read"]'));
assert.equal(document.activeElement,card('C').querySelector('.note-main'));
""")


def test_reverse_order_saves_and_refreshes_never_raise_an_old_total():
    menu(r"""
const a=ordinary('A'),b=ordinary('B');await open([a,b],2);
const first=press('A'),last=press('B');
saves[1].resolve(reply(saved(b),0));await last;check(0);
saves[0].resolve(reply(saved(a),1));await first;check(0);
reads[2].resolve({notifications:[saved(a),saved(b)],unread_total:0});await settle();
reads[1].resolve({notifications:[a,b],unread_total:2});await settle();
check(0);assert.equal(panel.querySelectorAll('.note-ack').length,0);
assert.equal(document.activeElement,card('B').querySelector('.note-main'));
""")


def test_failed_refresh_keeps_confirmed_row_and_total_without_guessing_siblings():
    menu(r"""
const a=row('A'),b=row('B');await open([a,b],2);
const change=press('A');saves[0].resolve(reply(saved(a),0));await change;
const error=new Error('Offline');reads[1].reject(error);await settle();
assert.deepEqual(errors,[error]);check(0);
assert.ok(card('A').querySelector('[aria-label="Acknowledged"]'));
assert.ok(card('B').querySelector('.note-acknowledge'));
""")


def test_pending_replies_cannot_update_another_account():
    menu(r"""
const a=row('A'),b=row('B'),c=ordinary('C');await open([a,b,c],3);
const change=press('A');saves[0].resolve(reply(saved(a),1));await change;
const last=press('C');session++;shown=baseline=17;
saves[1].resolve(reply(saved(c),0));await last;
reads[1].resolve({notifications:[saved(a),saved(b),c],unread_total:1});await settle();
assert.equal(shown,17);assert.equal(baseline,17);
assert.ok(card('B').querySelector('.note-acknowledge'));
assert.ok(card('C').querySelector('.note-ack'));
""")
