"""Exercise the bundled collector and actual HTTP intake with a synthetic authenticated session."""
import json
import logging

import pytest

from packages.contracts.schemas import RUM_LIMITS, RumSample
from tests.test_browser import browser, expect_loaded, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
URL = "/api/telemetry/rum"

# Supply deterministic entries to the bundled collector. Playwright's installed clock stubs
# performance.measure, so forward the app's actual draw calls, including buffered ones.
ENTRIES = """
Math.random=()=>0.01;
const native=PerformanceObserver;
const observers=new Map();
const draws=[];
window.PerformanceObserver=class extends native {
  constructor(cb){super(cb);this.cb=cb;}
  observe(options){
    if(!['paint','event','first-input','largest-contentful-paint','layout-shift','measure'].includes(options.type))
      return super.observe(options);
    observers.set(options.type,this);
    if(observers.has('layout-shift')&&observers.has('event'))document.documentElement.dataset.vitals='ready';
    if(options.type==='paint')emit('paint',[{name:'first-contentful-paint',startTime:1}]);
    if(options.type==='measure'&&options.buffered)emit('measure',draws);
  }
};
window.emit=(entryType,entries)=>observers.get(entryType).cb({
  getEntries:()=>entries.map(entry=>({entryType,duration:0,...entry}))
});
performance.measure=(name,options)=>{
  const entry={name,duration:options?.duration??performance.now()-options?.start};
  if(observers.has('measure'))emit('measure',[entry]);else draws.push(entry);
};
Object.defineProperty(performance,'interactionCount',{value:50});
window.nativeFetch=window.fetch;
"""


def test_sampled_page_reports_final_vitals_routes_and_failures(browser, live_server, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="rota.api.rum")

    def accepted(reply):
        # Keepalive responses can have no readable body in Chromium. Match the actual intake by request ID.
        assert reply.status == 200
        correlation = reply.headers["x-correlation-id"]
        row, = [record for record in caplog.records if record.name == "rota.api.rum"
                and record.msg == "rum_sample" and record.correlation_id == correlation]
        assert "synthetic-private-input" not in json.dumps(row.metrics)
        return row.metrics

    context, page = sign_in(browser, live_server, "coordinator", route="home")
    try:
        page.add_init_script(ENTRIES)
        page.reload(wait_until="domcontentloaded")
        expect_loaded(page, "home")
        page.locator('html[data-vitals=ready]').wait_for(state="attached")
        assert page.evaluate("nativeFetch===window.fetch")
        page.evaluate("""()=>{
          emit('largest-contentful-paint',[{startTime:111},{startTime:222}]);
          emit('layout-shift',[{startTime:10,value:0.1},{startTime:20,value:1,hadRecentInput:true},
            {startTime:410,value:0.2},{startTime:1500,value:0.25}]);
          emit('event',[{interactionId:7,duration:300},{interactionId:7,duration:290},
            {interactionId:14,duration:180},{interactionId:0,duration:900}]);
          performance.measure('render:rules',{start:1,duration:44});
          performance.measure('render:people:redraw',{start:1,duration:55});
          performance.measure('render:synthetic-private-input',{start:1,duration:66});
        }""")
        # A trusted input finalises LCP. Drain idle work before simulating backgrounding.
        page.keyboard.press("Shift")
        page.evaluate("()=>new Promise(resolve=>requestIdleCallback(()=>resolve()))")
        page.route("**/api/synthetic-private-input", lambda route: route.abort())
        page.route("**/api/refused", lambda route: route.fulfill(status=503, json={"error": {"code": "UNAVAILABLE"}}))
        page.evaluate("""async()=>{
          const api=await importBundle('api.js');
          for(const name of ['synthetic-private-input','refused'])
            await api.request('/api/'+name,{quiet:true}).catch(()=>{});
          const rum=await importBundle('rum.js');rum.reconnected();rum.reconnected();
          const stale=await importBundle('stale_bundle.js');
          stale.noticeServerBuild(stale.OWN_BUILD);stale.staleFault(new Error('synthetic-private-input'));
        }""")
        with page.expect_response(live_server + URL) as first:
            page.evaluate("""()=>{
              Object.defineProperty(document,'visibilityState',{value:'hidden'});
              Object.defineProperty(document,'hidden',{value:true});
              document.dispatchEvent(new Event('visibilitychange',{bubbles:true}));
            }""")
        reply = first.value
        received = accepted(reply)
        headers = reply.request.all_headers()
        assert headers.get("x-csrf-token") and headers.get("x-session-id") and "referer" not in headers
        body = {"metrics": received}
        assert reply.request.post_data_json == body
        metrics = RumSample.model_validate(body).metrics

        def values(name):
            return [m.value for m in metrics if m.name == name]

        assert values("lcp") == [222] and values("cls") == [0.3] and values("inp") == [180]
        assert values("api_error_rate").count(1) == 2
        assert values("sse_reconnects") == [2] and values("stale_bundle") == [0]
        routes = [(m.route, m.value) for m in metrics if m.name == "route_render"]
        assert any(r == "home" for r, _ in routes)
        assert ("rules", 44) in routes and ("other", 66) in routes and ("people", 55) not in routes
        with page.expect_response(live_server + URL) as second:
            page.evaluate("""async()=>{
              const stale=await importBundle('stale_bundle.js');
              stale.staleHooks({unsaved:()=>true,ask:()=>{},waiting:()=>{}});
              stale.noticeServerBuild('next');stale.updateAfter(true);
              window.dispatchEvent(new Event('pagehide'));
            }""")
        assert [(m["name"], m["value"]) for m in accepted(second.value)] == [
            ("sse_reconnects", 0), ("stale_bundle", 1)]
        monkeypatch.setitem(RUM_LIMITS, "per_minute", 1)
        status = page.evaluate("""async body=>{
          const api=await importBundle('api.js');
          const send=data=>fetch('/api/telemetry/rum',{method:'POST',headers:api.sampleHeaders(),
            body:JSON.stringify(data)}).then(r=>r.status);
          return [await send({...body,build:'synthetic-private-input'}),await send(body),await send(body)];
        }""", body)
        assert status[0] == 422 and status[-1] == 429
    finally:
        context.close()
