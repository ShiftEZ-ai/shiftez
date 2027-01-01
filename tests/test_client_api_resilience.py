"""Bounded JSON Retry-After parsing and typed transport recovery mappings."""
import json
import subprocess


def test_retry_after_parses_seconds_dates_and_rejects_bad_or_past_headers(client_modules):
    url = json.dumps((client_modules / 'api.js').as_uri())
    script = f"""const m=await import({url});const now=Date.parse('2026-12-30T00:00:00Z');
console.log(JSON.stringify({{seconds:m.retryAfterMs('2',now),fraction:m.retryAfterMs('1.5',now),
date:m.retryAfterMs('Wed, 30 Dec 2026 00:00:10 GMT',now),cap:m.retryAfterMs('999',now),past:m.retryAfterMs('Wed, 30 Dec 2026 00:00:00 GMT',now),bad:m.retryAfterMs('tomorrow',now),blank:m.retryAfterMs(' ',now)}}));"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], check=False, capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {'seconds': 2000, 'fraction': 1500, 'date': 10000, 'cap': 30000,
                                       'past': None, 'bad': None, 'blank': None}


def test_api_error_exposes_explicit_ux_mapping(client_modules):
    url = json.dumps((client_modules / 'api.js').as_uri())
    script = f"""const m=await import({url});console.log(JSON.stringify([
      new m.ApiError('PLAN_ENDED','x',402).ux,new m.ApiError('FORBIDDEN','x',403).ux,
      new m.ApiError('SESSION_EXPIRED','x',403).ux,new m.ApiError('DATABASE_UNAVAILABLE','x',503).ux,
      new m.ApiError('READ_UNAVAILABLE','x',0).ux,new m.ApiError('PLAN_LIMIT_REACHED','x',409).ux,
      new m.ApiError('ORGANISATION_PAUSED','x',401).ux]));"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], check=False, capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == ['billing', 'permission', 'authentication', 'maintenance', 'network', 'billing', 'permission']


def test_quiet_reads_do_not_emit_global_api_status_events(client_modules):
    url = json.dumps((client_modules / 'api.js').as_uri())
    script = f"""
const events = [];
globalThis.window = Object.assign(new EventTarget(), {{setTimeout, clearTimeout}});
globalThis.document = {{cookie: ''}};
globalThis.location = {{hash: '#schedule'}};
window.addEventListener('api-status', e => events.push(e.detail));
const m = await import({url});
globalThis.fetch = async (path) => {{
  if (path.includes('net-fail')) throw new TypeError('network down');
  return new Response(JSON.stringify({{error: {{code: 'FORBIDDEN', message: 'Denied'}}}}), {{status: 403, headers: {{'Content-Type': 'application/json'}}}});
}};
await m.get('/api/people/p1/card?partial=true&net-fail=1', {{quiet: true}}).catch(() => {{}});
await m.get('/api/people/p1/card?partial=true&http-fail=1', {{quiet: true}}).catch(() => {{}});
const afterQuiet = events.length;
await m.get('/api/people/p2/card?partial=true&net-fail=1').catch(() => {{}});
await m.get('/api/people/p2/card?partial=true&http-fail=1').catch(() => {{}});
console.log(JSON.stringify({{afterQuiet, emitted: events.map(e => [e.status, e.ux])}}));
"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], check=False, capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {'afterQuiet': 0, 'emitted': [[0, 'network'], [403, 'permission']]}
