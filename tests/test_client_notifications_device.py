"""Notifications This device row never offers desktop tab alerts when department or installation push is off."""
from tests.test_client_read_recovery import run


def test_this_device_row_gates_tab_alerts_on_department_and_server_push(client_modules):
    run(client_modules, r"""
const {thisDeviceRow}=await mod('notifications.js');
const status=readiness=>({enabled:readiness==='ready',readiness,public_key:'',key_id:'',installations:[],policy_revision:1,email_configured:false,
  policy:{push_enabled:readiness!=='disabled_by_department',lock_screen_detail:'generic',events:{},event_defaults:{}},preferences:null});
const render=(s,state)=>{const row=thisDeviceRow(s,state,()=>{});return {text:row.textContent,buttons:row.querySelectorAll('button').map(b=>b.textContent)};};

for(const state of ['off','on','blocked','unsupported','needs-install']){
  const deptOff=render(status('disabled_by_department'),state);
  assert.match(deptOff.text,/Your department hasn’t turned alerts on · updates appear in your Inbox/);
  assert.doesNotMatch(deptOff.text,/Alerts while open in a tab/);
  assert.deepEqual(deptOff.buttons,[]);

  const sysOff=render(status('disabled_by_system'),state);
  assert.match(sysOff.text,/Alerts are off for this server · updates appear in your Inbox/);
  assert.doesNotMatch(sysOff.text,/Alerts while open in a tab/);
  assert.deepEqual(sysOff.buttons,[]);
}

const missing=render(null,'off');
assert.match(missing.text,/Alerts aren’t ready on this server yet/);
assert.deepEqual(missing.buttons,[]);

// When both department and system push are on (not_configured = no VAPID keys yet), desktop keeps opt-in tab alerts.
const enabledOff=render(status('not_configured'),'off');
assert.match(enabledOff.text,/Alerts off/);
assert.deepEqual(enabledOff.buttons,['Turn on']);
const enabledBlocked=render(status('not_configured'),'blocked');
assert.match(enabledBlocked.text,/Turned off in the browser/);
assert.deepEqual(enabledBlocked.buttons,[]);
const enabledUnsupported=render(status('not_configured'),'unsupported');
assert.match(enabledUnsupported.text,/This browser can’t show alerts/);
assert.deepEqual(enabledUnsupported.buttons,[]);
""")
