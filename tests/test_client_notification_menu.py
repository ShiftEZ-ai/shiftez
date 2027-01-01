"""Run the bell menu and card actions in Node with controlled replies."""
from pathlib import Path
import subprocess

import pytest

from .test_client_app_fragments import cut
from .test_client_toast_save import FAKE_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def menu(case):
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    api = (SRC / 'api.ts').read_text(encoding='utf-8')
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    alerts = (SRC / 'inbox_alerts.ts').read_text(encoding='utf-8')
    source = '\n'.join([
        cut(dom, r'\n(export function el<.*?\n\})'),
        cut(alerts, r'\n(export const unreadCount=.*?)'
                    r'\nexport const freshReceiptSends'),
        cut(api, r'\n(function announceSave<.*?\n\})'),
        cut(app, r'\n(let inboxAlerts=freshInboxAlerts.*?'
                 r'function setUnreadBaseline.*?\})\n'),
        cut(app, r"\n(window.addEventListener\('rota-saved',e=>\{const \{activity:a,"
                 r".*?setUnreadBaseline\(null\);\}\);)"),
        cut(app, r'\n(function noteRead\(.*?\})\n'),
        cut(app, r'\nconst noteKindOf=[^\n]*\n(.*?const acknowledge=.*?;)\n'),
        cut(app, r'\n(function noteItem\(.*?function notificationsMenu\(.*?\n\})'),
        cut(app, r'\n(const NOTE_MENU=.*?;)\n'),
    ])
    script = FAKE_DOM + 'const window=new EventTarget();\n' + source + r"""
import assert from 'node:assert/strict';
const FSI='\u2068',TERMS={inbox:'Inbox'};
const icon=()=>null,skeleton=()=>el('div'),observeSize=()=>{};
const noteKindOf=n=>['bell','teal',n.kind],noteTitle=n=>n.title;
const noteMessage=n=>n.message,ago=()=>'Now';
const button=(label,run,kind,attrs={})=>Object.assign(el('button',attrs,label),{run});
const iconButton=(label,glyph,run,attrs)=>button(label,run,'',attrs);
let panel;const bell=el('button');body.append(bell);
const popover=(anchor,build)=>{
  const opened=panel=el('div');body.append(opened);build(opened,()=>opened.remove());
};
let session=1,shown,unreadShown=0;
const sessionKey=()=>session,sessionChanged=()=>false;
const showUnread=n=>{shown=n;unreadShown++;};
const notify=()=>{},commandRotas=()=>[],standingEnds=new Set();
const endDoubt=()=>{},changesPages=()=>false,automatic=()=>true;
const pulse=(n,title='New')=>{
  showUnread(n);const rise=beginInboxRise(inboxAlerts,n);seenUnread=inboxAlerts.seen;
  if(!rise)return ()=>[];
  return ()=>takeInboxArrivals(inboxAlerts,rise.seq,n,
    {notifications:[ordinary(title)],unread_total:n}).map(r=>r.id);
};
const errors=[],reportError=e=>errors.push(e),couldntLoad=x=>x;
let pending;const reads=[],saves=[],freshBackground=path=>{
  assert.equal(path,'/api/notifications?limit='+NOTE_MENU);
  const read=Promise.withResolvers();reads.push(read);
  const request=read.promise.finally(()=>{if(pending===request)pending=null;});
  return pending=request;
};
const background=path=>pending??freshBackground(path);
const command=(kind,payload,id,revision)=>{
  const save={kind,id,revision,...Promise.withResolvers()};
  saves.push(save);
  return save.promise.then(result=>announceSave(kind,payload,result,false,id,'key'));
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
  assert.equal(shown,n);assert.equal(seenUnread,n);assert.ok(panel.isConnected);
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
const last=press('C');session++;shown=17;setUnreadBaseline(17);
saves[1].resolve(reply(saved(c),0));await last;
reads[1].resolve({notifications:[saved(a),saved(b),c],unread_total:1});await settle();
assert.equal(shown,17);assert.equal(seenUnread,17);
assert.ok(card('B').querySelector('.note-acknowledge'));
assert.ok(card('C').querySelector('.note-ack'));
""")


def test_delayed_receipt_after_a_new_alert_does_not_roll_back_or_silence_it():
    menu(r"""
const a=ordinary('A');await open([a],2);
const action=press('A'),arrivals=pulse(3);
saves[0].resolve(reply(saved(a),1));await action;
assert.equal(shown,3);check(3);
assert.ok(card('A').querySelector('[aria-label="Read"]'));
reads[1].resolve({notifications:[saved(a)],unread_total:3});await settle();
check(3);assert.deepEqual(arrivals(),['New']);
""")


def test_menu_open_and_sibling_refresh_cannot_overtake_newer_alerts():
    menu(r"""
const a=row('A'),b=row('B');setUnreadBaseline(2);notificationsMenu(bell);
const first=pulse(3);
reads[0].resolve({notifications:[a,b],unread_total:2});await settle();
check(3);assert.deepEqual(first(),['New']);
const action=press('A');saves[0].resolve(reply(saved(a),1));await action;check(1);
const second=pulse(2,'Another');
reads[1].resolve({notifications:[saved(a),saved(b)],unread_total:1});await settle();
check(2);assert.ok(card('B').querySelector('[aria-label="Acknowledged"]'));
assert.deepEqual(second(),['Another']);
""")


@pytest.mark.parametrize('all_items', [False, True])
def test_dismissed_menu_still_records_current_save_before_next_arrival(all_items):
    menu('const all=' + str(all_items).lower() + ';' + r"""
const a=ordinary('A'),left=all?0:1;
await open(all?[a]:[a,ordinary('B')],left+1);
const action=all?panel.querySelector('.note-pop-head').querySelector('button').run()
                :press('A');
const original=panel.textContent;
panel.remove();bell.focus();
saves[0].resolve(all?{unread_total:0}:reply(saved(a),left));await action;
const confirmed=[shown,seenUnread,inboxAlerts.toasted];
assert.deepEqual(pulse(left+1)(),['New']);
assert.deepEqual(confirmed,[left,left,left]);assert.equal(reads.length,1);
assert.equal(panel.textContent,original);
assert.ok(card('A').querySelector('.note-ack'));
assert.ok(!panel.isConnected);assert.equal(document.activeElement,bell);
""")


def test_closed_menu_ignores_delayed_saves_and_sibling_refreshes_after_newer_pulse():
    menu(r"""
const a=row('A'),b=row('B'),c=ordinary('C');await open([a,b,c],3);
const receipt=press('A');saves[0].resolve(reply(saved(a),1));await receipt;
const last=press('C');panel.remove();const arrivals=pulse(2);
saves[1].resolve(reply(saved(c),0));await last;
reads[1].resolve({notifications:[saved(a),saved(b),c],unread_total:1});await settle();
assert.equal(shown,2);assert.equal(seenUnread,2);
assert.deepEqual(arrivals(),['New']);assert.equal(reads.length,2);
""")


def test_reopening_does_not_join_an_older_inflight_menu_read():
    menu(r"""
setUnreadBaseline(1);notificationsMenu(bell);panel.remove();
const arrivals=pulse(2);notificationsMenu(bell);assert.equal(reads.length,2);
reads[1].resolve({notifications:[ordinary('New')],unread_total:2});await settle();
reads[0].resolve({notifications:[ordinary('Old')],unread_total:1});await settle();
check(2);assert.ok(card('New'));assert.deepEqual(arrivals(),['New']);
""")


def test_dismissed_menu_save_cannot_replace_a_reopened_menus_total():
    menu(r"""
const a=ordinary('A');await open([a],2);
const action=press('A');panel.remove();notificationsMenu(bell);
reads[1].resolve({notifications:[saved(a),ordinary('B')],unread_total:3});
await settle();check(3);
saves[0].resolve(reply(saved(a),1));await action;check(3);
assert.equal(reads.length,2);
""")


def test_mark_all_respects_a_later_alert_and_non_menu_receipts_still_set_baseline():
    menu(r"""
const a=ordinary('A');await open([a],1);
const all=panel.querySelector('.note-pop-head').querySelector('button').run();
assert.equal(saves[0].kind,'notification.ack_all');
const arrivals=pulse(2);saves[0].resolve({unread_total:0});await all;
assert.ok(!panel.isConnected);assert.equal(seenUnread,2);assert.equal(shown,2);
assert.deepEqual(arrivals(),['New']);
const outside=ackNote(a);saves[1].resolve(reply(saved(a),1));await outside;
assert.equal(seenUnread,1);assert.equal(inboxAlerts.toasted,1);
""")
