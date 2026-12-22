"""Browser telemetry and interaction breadcrumbs: a closed vocabulary end to end, scoped to one organisation, bounded,
kept 30 days and read only by Developers and auditors. Every name and secret below is invented."""
from datetime import timedelta
import json
import logging
from pathlib import Path
import re
import subprocess

from pydantic import ValidationError
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.worker import main as worker
from packages.contracts import diagnostics as d, schemas as s
from .test_organisation_isolation import OTHER, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

POST, READ = "/api/client-telemetry", "/api/system/telemetry"
NAME, SECRET = "Zephyrine Quillfeather", "SENTINELtoken0123456789abcdef"
AT = "2026-11-17T08:09:10.123Z"
REFERENCE = "ab" * 12


def crumb(kind="action", target="button", detail=None):
    return {"at": AT, "kind": kind, "target": target, "detail": detail}


def fault(**changes):
    return {"kind": "uncaught_error", "route": "#people", "message": "TypeError: x.y is not a function",
            "frames": ["app.js:10:5"], "correlation_ids": [REFERENCE], "breadcrumbs": [crumb(detail="Save")], **changes}


def vital(value, metric="LCP", route="#home"):
    return {"kind": "vital", "route": route, "metric_name": metric, "value_ms": value}


def send(h, *events, role="staff", status=202, release="0.1.2+abcdef1"):
    response = h.client(role).post(POST, json={"release": release, "events": list(events)})
    assert response.status_code == status, response.text
    return response.json()


def rows(engine, organisation_id):
    with transaction(engine) as db:
        bind_organisation(db, organisation_id)
        E = m.ClientTelemetryEvent
        return list(db.scalars(select(E).where(E.organisation_id == organisation_id).order_by(E.created_at)))


# ---- The closed vocabulary ----

@pytest.mark.parametrize("given,kept", [
    (("route", f"#people/{NAME}?q={SECRET}", NAME), ("/people/[record]", None)),
    (("action", "button", f"Remove {NAME} from rota"), ("button", "Remove … from rota")),
    (("action", NAME, NAME), ("control", None)),
    (("action", "tab", "Save"), ("tab", "Save")),
    (("dialog", "dialog opened", f"Edit {NAME}’s leave"), ("dialog opened", "Edit … leave")),
    (("dialog", NAME, None), ("dialog", None)),
    (("api", f"GET /api/people/3f/{SECRET}/card", f"200 · 31 ms · {REFERENCE}"),
     ("GET /api/people/:id/:id/card", f"200 · 31 ms · {REFERENCE}")),
    (("api", "GET /api/account-links/quillfeather", f"404 {NAME}"), ("GET /api/account-links/:id", None)),
    (("api", "GET /api/people/zephyrine/card?q=x", None), ("GET /api/people/:id/card", None)),
    (("api", f"GET https://example.test/{NAME}", None), ("[redacted]", None)),
    (("error", "uncaught error", f"TypeError: {NAME} is unwell"), ("uncaught error", "TypeError: [details redacted]")),
    (("error", NAME, "TypeError: Cannot read properties of undefined (reading 'rows')"),
     ("unknown", "TypeError: Cannot read properties of undefined (reading 'rows')")),
])
def test_breadcrumbs_keep_only_listed_words_and_settle(given, kept):
    assert d.safe_breadcrumb(*given) == kept
    assert d.safe_breadcrumb(given[0], *kept) == kept  # reading a stored breadcrumb back changes nothing


@pytest.mark.parametrize("message,kept", [
    ("Uncaught ReferenceError: Cannot access 'panel' before initialization", "ReferenceError: Cannot access 'panel' before initialization"),
    *((f"ApiError: {code}", f"ApiError: {code}") for code in ("CATALOGUE_BUSY", "NOT_FOUND", "NETWORK_UNCERTAIN", "FORBIDDEN")),
    # A word in capitals is kept only when it is one of this application's own codes.
    *((f"{family}: {word}", f"{family}: [details redacted]") for family in ("Error", "ApiError")
      for word in ("MRN123", "ALICE", "WARD_7_QUILLFEATHER", "NOT_FOUND ALICE")),
    # A lookup by name must not leave the name behind.
    ("TypeError: Cannot read properties of undefined (reading 'Zephyrine')", "TypeError: [details redacted]"),
    ("TypeError: Cannot set properties of null (setting 'shortCode')", "TypeError: Cannot set properties of null (setting 'shortCode')"),
    (f"Unexpected token 'Q', \"{NAME}\" is not valid JSON", "Error: [details redacted]"),
    (f"SyntaxError: password={SECRET}", "SyntaxError: [details redacted]"),
    ("TypeError: Zoë is not a function", "TypeError: [details redacted]"),
    ("", "Error: [details redacted]"),
])
def test_error_words_are_the_engines_own_or_nothing(message, kept):
    assert d.safe_client_error(message) == kept == d.safe_client_error(kept)


def test_path_words_are_exactly_this_servers_own(h):
    """A new route adds its fixed words to API_PATH_PARTS (packages/contracts/diagnostics.py); an old one takes them away."""
    paths = [getattr(route, "path", "") for route in h.app.routes]
    fixed = {part for path in paths if path.startswith(("/api/", "/auth/", "/health/"))
             for part in path.split("/") if part and "{" not in part}
    assert set(d.API_PATH_PARTS) == fixed and len(d.API_PATH_PARTS) == len(fixed)


def test_every_kept_error_code_is_one_the_application_uses():
    root = Path(__file__).resolve().parents[1]
    files = [*root.glob("apps/**/*.py"), *root.glob("packages/**/*.py"), *root.glob("apps/web/src/*.ts")]
    source = "\n".join(path.read_text(encoding="utf-8") for path in files if path.name not in {"diagnostics.py", "generated.ts"})
    unused = [code for code in d.CLIENT_ERROR_CODES if not re.search(rf"['\"]{code}['\"]", source)]
    assert not unused, f"Not a code of this application: {unused}"


def test_vocabulary_has_no_common_name_and_is_what_the_client_uses(client_modules):
    assert not {"mark", "grant", "will", "may", "rose", "bill", "page", "day", "field"} & set(d.BREADCRUMB_WORDS)
    texts = [f"Remove {NAME} from rota", NAME, "Save", "1 of 20", f"“Edit” {NAME}…", "Auto-schedule"]
    errors = ["TypeError: a.b is not a function", f"TypeError: {NAME} is unwell", "TypeError: Zoë is not a function",
              "Uncaught (in promise) RangeError: Invalid time value", "Failed to fetch", "", NAME, "Error: MRN123",
              "Error: ALICE", "ApiError: STALE_REVISION", "TypeError: Cannot read properties of undefined (reading 'Zephyrine')"]
    paths = ["/api/people/zephyrine/card", "/api/people/3f/card?q=x", f"/api/account-links/{SECRET}", "/api/calendar-feed", "/invite/abc"]
    routes = ["#people", f"#people/{NAME}?q=x", "#system/telemetry", "#", "#home/a/b/c/d/e/f/g", "#%E0%A4%A"]
    script = f"""globalThis.document={{cookie:''}};
      const m=await import({json.dumps((client_modules / 'feedback_context.js').as_uri())});
      const [texts,errors,routes,paths]=JSON.parse(process.argv[1]);
      console.log(JSON.stringify([texts.map(t=>m.staticLabel(t)??null),errors.map(m.errorSummary),routes.map(m.routeTemplate),paths.map(m.apiPath)]));"""
    out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps([texts, errors, routes, paths])],
                         capture_output=True, text=True, check=True, timeout=15)
    labels, summaries, templates, targets = json.loads(out.stdout)
    assert labels == [d.static_label(value) for value in texts]
    assert summaries == [d.safe_client_error(value) for value in errors]
    assert templates[:4] == [d.route_template(value) for value in routes[:4]]
    assert templates[4] == "/home" + "/[record]" * 5 and templates[5] == "/[record]"
    assert targets == [d.api_target("GET " + path).removeprefix("GET ") for path in paths]
    assert targets[:3] == ["/api/people/:id/card", "/api/people/:id/card", "/api/account-links/:id"]
    assert not re.search("zephyrine|MRN123|ALICE|SENTINEL", out.stdout, re.I)


# ---- The client ----

CLIENT = r"""
const listeners={},timers=[];
globalThis.document={cookie:'rota_csrf=token',visibilityState:'visible',addEventListener(){},querySelector:()=>null};
globalThis.location={hash:'#people/%s',origin:'https://rota.test',href:'https://rota.test/'};
const sent=[];let answer=()=>new Response('{}',{status:202});
globalThis.fetch=async(path,o)=>{sent.push({path,headers:Object.fromEntries(o.headers),keepalive:o.keepalive,body:JSON.parse(o.body)});return answer();};
const base=%s;
const api=await import(base+'api.js'),context=await import(base+'feedback_context.js'),telemetry=await import(base+'client_telemetry.js');
globalThis.window={addEventListener:(k,f)=>{(listeners[k]??=[]).push(f);},setTimeout:f=>{timers.push(f);return timers.length;},clearTimeout(){}};
let signedIn=false;delete globalThis.PerformanceObserver;telemetry.installClientTelemetry({signedIn:()=>signedIn});
const fail=(error,filename='https://rota.test/assets/b1/app.js')=>listeners.error.forEach(f=>f({error,message:'Uncaught '+error.name+': '+error.message,filename,lineno:3,colno:4}));
const tick=async()=>{for(const f of timers.splice(0))f();await new Promise(r=>setImmediate(r));};
const typeError=(message,at='https://rota.test/assets/b1/app.js:120:7')=>Object.assign(new TypeError(message),{stack:'TypeError: '+message+'\n    at run ('+at+')'});
"""


def run_client(client_modules, body):
    script = CLIENT % (NAME.replace(" ", "%20"), json.dumps(client_modules.as_uri() + "/")) + body
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_client_batches_deduplicates_and_reports_only_a_signed_in_page(client_modules):
    got = run_client(client_modules, """
context.recordDialog('dialog opened','Edit %s');context.recordRequest('%s');
fail(typeError('a.b is not a function'));await tick();const before=sent.length;
signedIn=true;for(let i=0;i<4;i++)fail(typeError('a.b is not a function'));
fail(typeError('%s fell over'));
fail(typeError('a.b is not a function','chrome-extension://abc/content.js:1:2'),'chrome-extension://abc/content.js');
fail(new Error('ResizeObserver loop limit exceeded'));
await tick();await tick();
fail(typeError('a.b is not a function'));await tick();  // the same error again within a minute is held
console.log(JSON.stringify({before,sent}));""" % (NAME, REFERENCE, NAME))
    assert got["before"] == 0 and len(got["sent"]) == 1
    request = got["sent"][0]
    assert request["path"] == POST and request["headers"]["x-csrf-token"] == "token" and request["keepalive"] is True
    first, second = request["body"]["events"]
    assert first["count"] == 5 and first["frames"] == ["app.js:120:7"] and first["route"] == "/people/[record]"
    assert first["correlation_ids"] == [REFERENCE] and first["breadcrumbs"][0]["detail"] == "Edit …"
    assert second["message"] == "TypeError: [details redacted]"
    assert "Zephyrine" not in json.dumps(got) and "Quillfeather" not in json.dumps(got)
    assert len(s.ClientTelemetryBatch.model_validate(request["body"]).events) == 2  # the server's own contract takes it


def test_a_refused_or_lost_report_is_dropped_without_an_error_of_its_own(client_modules):
    got = run_client(client_modules, """
signedIn=true;answer=()=>new Response('{}',{status:429,headers:{'Retry-After':'60'}});
fail(typeError('a.b is not a function'));await tick();await tick();
const errors=context.recentErrors().length,steps=context.recentBreadcrumbs().filter(c=>c.kind==='api').length;
fail(typeError('c.d is not a function'));await tick();const paused=sent.length;
api.clearSessionState();await tick();
answer=()=>{throw new TypeError('Failed to fetch');};fail(typeError('e.f is not a function'));await tick();await tick();
console.log(JSON.stringify({errors,steps,paused,after:sent.length,last:sent.at(-1).body.events.map(e=>e.message),end:context.recentErrors().length}));""")
    assert got == {"errors": 0, "steps": 0, "paused": 1, "after": 2, "last": ["TypeError: e.f is not a function"], "end": 0}


def test_requests_leave_a_step_and_the_ring_is_bounded_and_cleared(client_modules):
    got = run_client(client_modules, """
answer=()=>new Response('{}',{status:200,headers:{'X-Correlation-ID':'%s'}});globalThis.fetch=async()=>answer();
await api.request('/api/people/3f2a/card?q=%s');await api.request('/api/pulse');
const step=context.recentBreadcrumbs();
for(let i=0;i<70;i++)context.recordDialog('panel opened','person');const full=context.recentBreadcrumbs().length;
context.clearFeedbackContext();console.log(JSON.stringify({step,full,cleared:context.recentBreadcrumbs().length}));""" % (REFERENCE, SECRET))
    step, = got["step"]
    assert step["kind"] == "api" and step["target"] == "GET /api/people/:id/card"
    assert step["detail"].startswith("200 · ") and step["detail"].endswith(" ms · " + REFERENCE)
    assert got["full"] == s.FEEDBACK_LIMITS["breadcrumbs"] and got["cleared"] == 0


def test_a_control_says_its_kind_and_static_words_never_a_value_or_record(client_modules):
    got = run_client(client_modules, """
// A control in a page: its own attributes, and whether each selector finds it, an ancestor or a descendant.
const control=(tag,{attrs={},text='',inside=[],holds=[]}={})=>{const node={localName:tag,textContent:text,value:'%s',getAttribute:k=>attrs[k]??null,
  closest:q=>q.startsWith('button,')?node:inside.some(x=>q.includes(x))?node:null,querySelector:q=>holds.some(x=>q.includes(x))?node:null};return node;};
console.log(JSON.stringify([
  control('button',{text:'Save'}),control('button',{text:'Remove %s'}),control('a',{text:'%s',holds:['bdi']}),
  control('input',{attrs:{type:'text','aria-label':'Search'}}),control('input',{attrs:{type:'checkbox','aria-label':'Select all'}}),
  control('textarea',{inside:['[data-private]']}),control('button',{text:'Edit',inside:['td']}),
  control('div',{attrs:{role:'option'},text:'Save'}),control('button',{attrs:{role:'tab'},text:'Audit log'}),
  control('button',{attrs:{'data-action':'open-filters'},text:'⋯'})].map(context.controlUsed)));""" % (NAME, NAME, NAME))
    assert got == [{"target": "button", "detail": "Save"}, {"target": "button", "detail": "Remove …"}, {"target": "link"},
                   {"target": "field"}, {"target": "checkbox", "detail": "Select all"}, None, {"target": "button"},
                   {"target": "option"}, {"target": "tab", "detail": "Audit …"}, {"target": "button", "detail": "open filters"}]


# ---- The contract, the endpoint and storage ----

@pytest.mark.parametrize("event", [
    vital(-1), vital(600_001), vital(float("1e400")), {**vital(5), "metric_name": "CLS"}, {**vital(5), "message": "x"},
    {**vital(5), "breadcrumbs": [crumb()]}, {**vital(5), "count": 2}, {"kind": "vital", "route": "#home"}, fault(value_ms=4),
    fault(frames=[f"https://example.test/{NAME}.js:1:2"]), fault(frames=["app.js:1:2"] * 9), fault(breadcrumbs=[crumb()] * 21),
    fault(correlation_ids=[NAME]), fault(count=0), fault(kind="note"), fault(person=NAME), fault(message="x" * 301), fault(route=""),
])
def test_events_outside_the_contract_are_refused(event):
    with pytest.raises(ValidationError):
        s.ClientTelemetryBatch(events=[event])


def test_batches_are_bounded():
    for events in ([], [vital(1)] * 21):
        with pytest.raises(ValidationError):
            s.ClientTelemetryBatch(events=events)
    assert s.ClientTelemetryBatch(events=[vital(1)], release=NAME).release == "unknown"


def test_what_is_logged_and_stored_never_names_a_person_or_keeps_a_credential(h, caplog):
    caplog.set_level(logging.INFO, logger="rota.web")
    assert send(h, fault(route=f"#people/{NAME}?token={SECRET}", message=f"TypeError: {NAME} {SECRET}", breadcrumbs=[
        crumb(detail=f"Open {NAME}"), crumb("api", f"GET /api/account-links/{SECRET}", SECRET)]), vital(2400.5),
        release=SECRET) == {"accepted": 2, "stored": 2}
    error, measure = rows(h.app.state.engine, h.seed["organisation_id"])
    if error.kind == "vital":
        error, measure = measure, error
    assert (error.department_id, error.route, error.release) == (h.seed["department_id"], "/people/[record]", "unknown")
    assert error.message == "TypeError: [details redacted]" and len(error.fingerprint) == 64
    assert [c["detail"] for c in error.breadcrumbs] == ["Open …", None]
    assert (measure.metric_name, measure.value_ms, measure.fingerprint, measure.message) == ("LCP", 2400.5, None, None)
    logged = [r for r in caplog.records if r.name == "rota.web"]
    assert [r.getMessage() for r in logged] == ["client_telemetry_error", "client_telemetry_vital"]
    assert logged[0].fingerprint == error.fingerprint and logged[0].department_id == h.seed["department_id"]
    assert {r.client_release for r in logged} == {"unknown"}
    assert logged[1].metric_name == "LCP" and logged[1].value_ms == 2400.5 and logged[1].correlation_id
    kept = json.dumps([[str(v) for v in vars(r).values()] for r in (error, measure, *logged)])
    assert not [word for word in (*NAME.split(), SECRET, h.seed["identities"]["staff"]) if word in kept]


def test_only_a_signed_in_same_origin_page_may_report(h):
    from fastapi.testclient import TestClient
    body = {"events": [vital(1)]}
    stranger = TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin})
    assert stranger.post(POST, json=body).status_code == 401
    client = h.client("staff")
    assert client.post(POST, json=body, headers={"origin": "https://elsewhere.test"}).status_code == 403
    assert client.post(POST, json=body, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert client.post(POST, content=b"{" + b" " * s.CLIENT_TELEMETRY_LIMITS["body_bytes"],
                       headers={"content-type": "application/json"}).status_code == 413
    assert rows(h.app.state.engine, h.seed["organisation_id"]) == []


def test_reports_have_their_own_limit(h):
    object.__setattr__(h.settings, "rate_client_telemetry_per_minute", 2)
    send(h, vital(1)), send(h, vital(2))
    refused = h.client("staff").post(POST, json={"events": [vital(3)]})
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) >= 1
    send(h, vital(4), role="coordinator")  # the limit is each person's own
    h.get("staff", "/api/me")  # and holds back nothing else


def test_an_organisation_shares_one_limit_and_refused_reports_are_not_stored(h, caplog):
    assert (h.settings.rate_client_telemetry_per_minute, h.settings.rate_client_telemetry_organisation_per_minute) == (10, 60)
    object.__setattr__(h.settings, "rate_client_telemetry_organisation_per_minute", 2)
    send(h, vital(1)), send(h, vital(2), role="coordinator")
    caplog.set_level(logging.INFO, logger="rota.web")
    caplog.clear()
    send(h, vital(3), role="approver", status=429)
    assert len(rows(h.app.state.engine, h.seed["organisation_id"])) == 2
    assert not [r for r in caplog.records if r.name == "rota.web"]  # a flood fills neither the table nor the log


def test_reading_the_summary_is_limited(h):
    object.__setattr__(h.settings, "rate_client_telemetry_reads_per_minute", 2)
    assert [h.client("operator").get(READ).status_code for _ in range(3)] == [200, 200, 429]
    assert h.client("auditor").get(READ).status_code == 200


def fill(h, *events):
    """Rows as already stored: (kind, how many, age)."""
    with transaction(h.app.state.engine, write=True) as db:
        for kind, count, age in events:
            shape = {"metric_name": "LCP", "value_ms": 9} if kind == "vital" else {"fingerprint": "a" * 64, "message": "Error: [details redacted]"}
            db.add_all(m.ClientTelemetryEvent(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
                                              kind=kind, route="/home", release="0.1.2", created_at=m.now() - age, **shape) for _ in range(count))


def test_a_department_keeps_a_days_rows_errors_first_and_only_logs_the_rest(h, monkeypatch, caplog):
    assert (s.CLIENT_TELEMETRY_LIMITS["rows_per_day"], s.CLIENT_TELEMETRY_LIMITS["vital_rows_per_day"]) == (5000, 4000)
    monkeypatch.setitem(s.CLIENT_TELEMETRY_LIMITS, "rows_per_day", 6)
    monkeypatch.setitem(s.CLIENT_TELEMETRY_LIMITS, "vital_rows_per_day", 4)
    fill(h, ("vital", 3, timedelta(hours=1)), ("vital", 9, timedelta(hours=25)))  # yesterday's no longer count
    caplog.set_level(logging.INFO, logger="rota.web")
    assert send(h, vital(1), fault()) == {"accepted": 2, "stored": 1}  # the error takes the last place waits may use
    assert send(h, vital(2), fault(), fault(message="Failed to fetch"), fault(message="Load failed")) == {"accepted": 4, "stored": 2}
    assert send(h, fault()) == {"accepted": 1, "stored": 0}
    names = [r.getMessage() for r in caplog.records if r.name == "rota.web"]
    assert names.count("client_telemetry_error") == 5 and names.count("client_telemetry_vital") == 2
    assert [r.shed for r in caplog.records if r.getMessage() == "client_telemetry_shed"] == [1, 2, 1]
    kept = [row.kind for row in rows(h.app.state.engine, h.seed["organisation_id"])]
    assert (kept.count("uncaught_error"), kept.count("vital")) == (3, 12)


def test_a_summary_reads_only_the_newest_rows_of_each_kind(h, monkeypatch):
    from apps.api.services import client_telemetry
    fill(h, ("uncaught_error", 4, timedelta(hours=1)), ("uncaught_error", 4, timedelta(days=2)), ("vital", 8, timedelta(hours=2)))
    data = h.get("operator", READ)
    assert (data["errors_window"], data["metrics"][0]["samples"], data["truncated"], data["rows_limit"]) == (8, 8, False, 5000)
    monkeypatch.setitem(client_telemetry.LIMITS, "summary_rows", 5)
    statements = []
    listen = lambda conn, cursor, statement, *rest: statements.append(statement)  # noqa: E731
    event.listen(h.app.state.engine, "before_cursor_execute", listen)
    try:
        data = h.get("operator", READ)
    finally:
        event.remove(h.app.state.engine, "before_cursor_execute", listen)
    assert (data["errors_24h"], data["errors_window"], data["metrics"][0]["samples"], data["truncated"]) == (4, 5, 5, True)
    grouped = [q for q in statements if "client_telemetry_events" in q and ("GROUP BY" in q or "OVER (" in q or "sum(" in q)]
    assert len(grouped) == 6 and all("LIMIT" in q.split("AS anon_", 1)[0] for q in grouped)


def test_an_unattended_page_reporting_itself_is_not_session_activity(h, monkeypatch):
    from apps.api import main
    client, clock, asked = h.client("staff"), main.auth_clock, []

    class Clock:
        def __getattr__(self, name):
            return getattr(clock, name)

        def now(self):
            asked.append(True)
            return clock.now()

    monkeypatch.setattr(main, "auth_clock", Clock())
    assert client.post(POST, json={"events": [vital(1)]}).status_code == 202 and not asked
    assert client.get("/api/me").status_code == 200 and asked


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_telemetry_is_read_with_system_operations_only(h, role):
    from .governance_support import identity
    if role not in h.seed["identities"] and role != s.INSTALLATION_ADMIN_ROLE:
        identity(h, role, [role])
    allowed = role in s.PERMISSIONS["system.operations"]
    assert h.client(role).get(READ).status_code == (200 if allowed else 403)


def test_summary_groups_errors_and_ranks_waits(h):
    empty = h.get("operator", READ)
    assert empty["errors_window"] == 0 and empty["error_groups"] == empty["metrics"] == empty["route_metrics"] == []
    send(h, fault(count=3), *(vital(value) for value in range(100, 1100, 100)), vital(300, "INP"), vital(40, "route_render", "#people"))
    send(h, fault(route="#home", correlation_ids=["cd" * 12]),
         fault(kind="unhandled_rejection", message="Failed to fetch"), role="coordinator", release="0.1.3")
    with transaction(h.app.state.engine, write=True) as db:  # outside the window, and older than a day
        old = dict(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"], kind="uncaught_error",
                   route="/rules", release="0.1.0", fingerprint="e" * 64, message="Error: [details redacted]")
        db.add_all([m.ClientTelemetryEvent(**old, created_at=m.now() - timedelta(days=8)),
                    m.ClientTelemetryEvent(**old, created_at=m.now() - timedelta(days=2))])
    data = h.get("auditor", READ)
    assert (data["errors_24h"], data["errors_window"], data["affected_routes"], data["error_groups_total"]) == (5, 6, 3, 3)
    group = next(g for g in data["error_groups"] if g["count"] == 4)
    assert group["routes"] == ["/people", "/home"] and group["routes_total"] == 2 and group["release"] == "0.1.3"
    assert group["correlation_ids"] == ["cd" * 12, REFERENCE] and group["breadcrumbs"][0]["detail"] == "Save"
    assert [g["last_seen_at"] for g in data["error_groups"]] == sorted((g["last_seen_at"] for g in data["error_groups"]), reverse=True)
    lcp = next(x for x in data["metrics"] if x["metric_name"] == "LCP")
    assert lcp == {"metric_name": "LCP", "p50": 500, "p75": 800, "p95": 1000, "samples": 10, "budget_ms": 2500}
    assert {(x["route"], x["metric_name"], x["p75"], x["budget_ms"]) for x in data["route_metrics"]} == {
        ("/home", "LCP", 800, 2500), ("/home", "INP", 300, 200), ("/people", "route_render", 40, None)}


@pytest.mark.parametrize("changes", [
    {"kind": "vital"}, {"fingerprint": None}, {"metric_name": "LCP"}, {"value_ms": 2.0}, {"count": 0}, {"kind": "note"},
    {"department_id": "00000000-0000-4000-8000-000000000000"},
])
def test_the_database_refuses_an_event_of_neither_shape(h, changes):
    with pytest.raises(IntegrityError), transaction(h.app.state.engine, write=True) as db:
        db.add(m.ClientTelemetryEvent(**{"organisation_id": h.seed["organisation_id"], "department_id": h.seed["department_id"],
                                         "kind": "uncaught_error", "route": "/home", "release": "0.1.2", "fingerprint": "f" * 64, **changes}))
        db.flush()


def test_one_organisations_telemetry_never_reaches_another(tenants):  # noqa: F811
    from datetime import date
    h, owner, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    with transaction(owner, write=True) as db:
        for identity_id, department in ((h.seed["identities"]["admin"], h.seed["department_id"]),
                                        (other["identities"][OTHER + "admin"], other["department_id"])):
            db.add(m.RoleBinding(identity_id=identity_id, department_id=department, role="auditor", starts_on=date(2020, 1, 1)))
    send(h, fault(), vital(100), role="admin")
    mine = h.get("admin", READ)
    assert mine["errors_window"] == 1 and len(mine["metrics"]) == 1
    theirs = h.get(OTHER + "admin", READ)
    assert theirs["errors_window"] == 0 and theirs["error_groups"] == theirs["metrics"] == []
    send(h, fault(count=2), role=OTHER + "admin")
    assert h.get("admin", READ)["errors_window"] == 1 and h.get(OTHER + "admin", READ)["errors_window"] == 2
    with transaction(owner, write=True) as db:  # the department must belong to the row's organisation
        bind_organisation(db, here)
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(m.ClientTelemetryEvent(organisation_id=here, department_id=other["department_id"], kind="uncaught_error",
                                          route="/home", release="0.1.2", fingerprint="f" * 64))
            db.flush()
    if owner.dialect.name != "postgresql":
        return
    engine = h.app.state.engine  # owns no table, so row security applies whatever a query asks for
    count = select(func.count()).select_from(m.ClientTelemetryEvent)
    for bound, visible in ((None, 0), (here, 2), (there, 1)):
        with transaction(engine) as db:
            if bound:
                bind_organisation(db, bound)
            assert db.scalar(count) == visible
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(text("INSERT INTO client_telemetry_events (id, created_at, organisation_id, department_id, kind,"
                                " route, release, fingerprint) VALUES ('synthetic', now(), :org, :dep, 'uncaught_error', '/', 'x', 'f')"),
                           {"org": here if bound == there else there,
                            "dep": h.seed["department_id"] if bound == there else other["department_id"]})
            assert error.value.orig.sqlstate == "42501"
            db.rollback()


def test_worker_deletes_expired_telemetry_of_every_organisation_in_bounded_batches(tenants, monkeypatch):  # noqa: F811
    h, owner, other, _ = tenants
    places = ((h.seed["organisation_id"], h.seed["department_id"]), (other["organisation_id"], other["department_id"]))
    for organisation_id, department_id in places:
        with transaction(owner, write=True) as db:
            bind_organisation(db, organisation_id)
            db.add_all(m.ClientTelemetryEvent(organisation_id=organisation_id, department_id=department_id, kind="vital", route="/home",
                                              release="0.1.2", metric_name="LCP", value_ms=age, created_at=m.now() - timedelta(days=age))
                       for age in (29, 31, 40))
    engine = h.app.state.engine
    monkeypatch.setattr(worker, "_telemetry_pruned", {})
    assert worker.prune_client_telemetry(engine, batch=1) == 2
    assert worker.prune_client_telemetry(engine, batch=2) == 2  # a full batch is followed at once
    assert worker.prune_client_telemetry(engine) == 0  # then at most every 10 minutes
    assert [[row.value_ms for row in rows(engine, organisation_id)] for organisation_id, _ in places] == [[29], [29]]


def test_a_failed_prune_never_stops_the_worker(h, monkeypatch, caplog):
    monkeypatch.setattr(worker, "prune_client_telemetry", lambda engine: 1 / 0)
    worker.housekeeping(h.app.state.engine, h.settings)
    assert "client_telemetry_prune_failed" in caplog.text


# ---- Feedback carries the same steps ----

def test_feedback_keeps_the_steps_and_reads_them_back_redacted(h):
    steps = [crumb("route", f"#people/{NAME}"), crumb(detail=f"Remove {NAME}"), crumb("dialog", "dialog opened", "Edit leave"),
             crumb("error", "uncaught error", f"Error: {SECRET}")]
    sent = h.client("staff").post("/api/feedback", headers={"Idempotency-Key": "00000000-0000-4000-8000-000000000001"}, json={
        "kind": "problem", "message": "It did not save", "route": "#people", "breadcrumbs": steps})
    assert sent.status_code == 200, sent.text
    report = h.get("operator", "/api/feedback/" + sent.json()["id"])
    assert [(c["target"], c["detail"]) for c in report["breadcrumbs"]] == [
        ("/people/[record]", None), ("button", "Remove …"), ("dialog opened", "Edit leave"), ("uncaught error", "Error: [details redacted]")]
    with transaction(h.app.state.engine) as db:
        stored = json.dumps(db.get(m.FeedbackReport, sent.json()["id"]).breadcrumbs)
    assert not [word for word in (*NAME.split(), SECRET) if word in stored]


def test_feedback_steps_are_optional_and_bounded():
    given = {"kind": "question", "message": "Where?", "route": "#home"}
    assert s.FeedbackCreate(**given).breadcrumbs == []
    assert len(s.FeedbackCreate(**given, breadcrumbs=[crumb()] * 50).breadcrumbs) == 50
    for steps in ([crumb()] * 51, [{**crumb(), "value": NAME}], [crumb(kind="keys")], [crumb(target="x" * 301)]):
        with pytest.raises(ValidationError):
            s.FeedbackCreate(**given, breadcrumbs=steps)
