"""An async button must respect its view's current hold when busy cleanup finishes."""
import subprocess

from .client_clock import RUNNING_CLOCK
from .test_client_toast_save import FAKE_DOM

SCRIPT = r"""
import assert from 'node:assert/strict';
// The test moves the clock by hand, so the spinner and performance.now share the same virtual time.
virtualClock=false;
globalThis.window=globalThis;
const events=new EventTarget();
window.addEventListener=events.addEventListener.bind(events);
window.removeEventListener=events.removeEventListener.bind(events);
window.dispatchEvent=events.dispatchEvent.bind(events);
globalThis.performance={now:()=>clock};
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const advance=async ms=>{
  const end=clock+ms;
  while(timers.size){
    const [id,t]=[...timers].sort((a,b)=>a[1].at-b[1].at)[0];
    if(t.at>end)break;
    timers.delete(id);
    clock=t.at;
    t.run();
    await flush();
  }
  clock=end;
};
const {button,holdAfterPress}=await import(process.argv[1]);
for(const reject of [false,true]){
  for(const slow of [false,true]){
    for(const hold of [false,true]){
      const scenario=JSON.stringify({reject,slow,hold});
      let held=false,finish;
      const action=()=>new Promise((resolve,refuse)=>{
        finish=()=>reject?refuse(new Error('Refused')):resolve();
      });
      const btn=holdAfterPress(button('Save',action),()=>held);
      body.append(btn);
      btn.click();
      assert.equal(btn.disabled,true,scenario);
      assert.equal(btn.getAttribute('aria-busy'),'true',scenario);
      await advance(slow?350:50);
      assert.equal(btn.classList.contains('is-busy'),slow,scenario);
      if(!slow)held=hold;
      finish();
      await flush();
      if(slow){
        // The action settled, but the spinner still owns the button until 700 ms.
        await advance(349);
        assert.equal(btn.disabled,true,scenario);
        assert.equal(btn.getAttribute('aria-busy'),'true',scenario);
        held=hold;
        await advance(1);
      }
      assert.equal(btn.hasAttribute('aria-busy'),false,scenario);
      assert.equal(btn.classList.contains('is-busy'),false,scenario);
      assert.equal(btn.disabled,hold,scenario);
      btn.remove();
    }
  }
}
"""


def test_async_button_rechecks_hold_after_busy_cleanup(client_modules):
    result = subprocess.run(
        ['node', '--input-type=module', '-e', FAKE_DOM + RUNNING_CLOCK + SCRIPT, (client_modules / 'dom.js').as_uri()],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
