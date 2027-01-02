import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from apps.api.logging_setup import JsonFormatter
from packages.contracts.schemas import RUM_LIMITS, RumMetric, RumSample
from packages.web_assets import available_bundle_version
from tests.clock_support import freeze_clock
from tests.test_client_command_confirm import run
from tests.test_client_submit_save_hold import HELD_REPLIES, run_api
from tests.test_organisation_isolation import OTHER, tenants  # noqa: F401
from tests.test_postgres_roles import runtime  # noqa: F401
from tests.test_session_hardening import expiry, session_of, shift_session

URL = "/api/telemetry/rum"
LCP = {"name": "lcp", "value": 1200.5, "route": "home"}
SAMPLE = {"metrics": [LCP]}


def test_api_samples_exclude_outcomes_from_a_previous_session(client_modules):
    got = run_api(client_modules, HELD_REPLIES + r"""
const samples=[],codes=[];
const download=()=>api.downloadBlob('/api/export',{method:'POST'}).then(()=>'ok',e=>e.code);
for(const [send,reply] of [[closure,'ok'],[closure,'lose'],[download,'refuse']]){
  const old=send();await until('request sent',()=>held.length);
  api.clearSessionState();await signInAgain();
  api.observeApi(failed=>samples.push(failed));
  held.shift()[reply]();codes.push(await old);
  api.observeApi();
}
api.observeApi(failed=>samples.push(failed));
const save=closure();await until('new closure sent',()=>held.length);
held.shift().ok();codes.push(await save);
const file=download();held.shift().refuse();codes.push(await file);
console.log(JSON.stringify({samples,codes}));
""")
    assert got == {"samples": [False, True], "codes": ["SESSION_CHANGED"] * 3 + ["ok", "SYNTHETIC"]}


# A read with no answer at all, one whose body never ends, a lost one and a refused one, on the virtual clock.
ENDINGS = r"""
const samples=[];m.observeApi(failed=>samples.push(failed));
const end=sent=>sent.then(()=>'ok',e=>e.code);
globalThis.fetch=async(path,{signal})=>{
  const aborted=fail=>signal?.addEventListener('abort',()=>fail(signal.reason));
  if(path.endsWith('silent'))return new Promise((_,fail)=>aborted(fail));
  if(path.endsWith('stalled'))return new Response(new ReadableStream({start(body){aborted(e=>body.error(e));}}));
  if(path.endsWith('lost'))throw new TypeError('connection lost');
  return new Response(JSON.stringify({error:{code:'SYNTHETIC',message:'Refused'}}),{status:422});
};
"""


def test_a_timed_out_read_is_sampled_once_whether_or_not_its_reply_began(client_modules):
    got = run(client_modules, "()=>'ok'", ENDINGS + r"""
const got={};
for(const name of ['silent','stalled']){
  samples.length=0;got[name]=[await end(m.get('/api/'+name)),...samples];
}
samples.length=0;const left=end(m.get('/api/silent'));m.leavePage();got.left=[await left,...samples];
console.log(JSON.stringify(got));
""")
    assert got == {"silent": ["READ_TIMEOUT", True], "stalled": ["READ_TIMEOUT", False], "left": ["PAGE_LEFT"]}


def test_api_samples_exclude_reads_dropped_while_support_access_is_left(client_modules):
    got = run(client_modules, "()=>'ok'", ENDINGS + r"""
const names=['silent','stalled','lost','refused'],before=await end(m.get('/api/refused'));
const reads=names.map(name=>end(m.get('/api/'+name))),file=end(m.downloadBlob('/api/refused'));
m.dropReads();
console.log(JSON.stringify({before,codes:await Promise.all(reads),file:await file,samples}));
""")
    assert got == {"before": "SYNTHETIC", "codes": ["SESSION_CHANGED"] * 4, "file": "SYNTHETIC", "samples": [True]}


@pytest.mark.parametrize("bad", [
    {"name": "secret"}, {"route": "other?secret"}, {"status": "private"}, {"value": -1},
    {"value": 600001}, {"value": True}, {"value": "1"}, {"value": float("nan")}, {"value": float("inf")},
    {"name": "cls", "value": 101}, {"name": "api_error_rate", "value": 2},
    {"name": "sse_reconnects", "value": 1.5}, {"name": "sse_reconnects", "value": 601},
    {"name": "stale_bundle", "value": 0.5},
])
def test_rum_contract_is_strict_and_bounded(bad):
    with pytest.raises(ValidationError):
        RumSample.model_validate({"metrics": [{**LCP, **bad}]})


def test_only_authenticated_bounded_samples_reach_logs(h, caplog):
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        assert anon.post(URL, json=SAMPLE, headers={"origin": h.settings.public_origin}).status_code == 401
    client = h.client("staff")
    key = session_of(h, "staff")
    shift_session(h, key, expires_in=timedelta(minutes=5))
    before = expiry(h, key)
    marker = "synthetic-private-input"
    with caplog.at_level(logging.INFO):
        assert client.post(URL, headers={"x-csrf-token": ""}, json=SAMPLE).status_code == 403
        assert client.post(URL, headers={"origin": "https://other.invalid"}, json=SAMPLE).status_code == 403
        assert client.post(URL, headers={"x-session-id": "other"}, json=SAMPLE).status_code == 401
        assert client.post(URL, content=b" " * (RUM_LIMITS["body_bytes"] + 1)).status_code == 413
        for invalid in ({"metrics": []}, {"metrics": [LCP] * 21}, {**SAMPLE, "build": marker},
                        {**SAMPLE, "sample_rate": 1}, {"metrics": [{**LCP, "route": marker}]}):
            assert client.post(URL, json=invalid).status_code == 422
        headers = {"x-rota-client": marker, "x-refresh-correlation-id": marker}
        reply = client.post(URL + "?search=" + marker, json=SAMPLE, headers=headers)
    assert reply.status_code == 200 and reply.json() == {"accepted": True}
    assert expiry(h, key) == before
    rows = [JsonFormatter().format(record) for record in caplog.records if record.name.startswith("rota.")]
    assert marker not in "".join(rows)
    row, = [json.loads(line) for line in rows if json.loads(line)["message"] == "rum_sample"]
    assert row["build"] == available_bundle_version()
    assert row["metrics"] == [LCP] and row["sample_rate"] == 10
    assert row["organisation_id"] == h.seed["organisation_id"]
    assert row["correlation_id"] == reply.headers["X-Correlation-ID"]
    assert not {"identity_id", "session_id", "department_id", "display_name"} & row.keys()


def test_rum_uses_only_the_authenticated_organisation(tenants, caplog):
    h, _, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    assert here != there
    with caplog.at_level(logging.INFO, logger="rota.api.rum"):
        staff = h.client("staff")
        assert staff.post(URL, json={**SAMPLE, "organisation_id": there}).status_code == 422
        replies = [client.post(URL, json=SAMPLE) for client in (staff, h.client(OTHER + "staff"))]
    assert [reply.status_code for reply in replies] == [200, 200]
    assert [(row.correlation_id, row.organisation_id) for row in caplog.records if row.msg == "rum_sample"] == [
        (reply.headers["X-Correlation-ID"], organisation) for reply, organisation in zip(replies, (here, there), strict=True)
    ]


def test_shared_limit_is_per_authenticated_identity(h, monkeypatch):
    freeze_clock(monkeypatch)
    staff = h.client("staff")
    monkeypatch.setitem(RUM_LIMITS, "per_minute", 2)
    assert [staff.post(URL, json=SAMPLE).status_code for _ in range(3)] == [200, 200, 429]
    assert h.client("coordinator").post(URL, json=SAMPLE).status_code == 200


def test_alert_config_defines_rum_slo_thresholds():
    config = Path("infra/service/rum-alerts.yml").read_text()
    path = Path("infra/service/rum-runbook.md")
    assert str(path) in config
    runbook = path.read_text()
    for metric in get_args(RumMetric.model_fields["name"].annotation):
        assert f"metric: {metric}\n" in config and metric in runbook
    assert "2,500 ms" in runbook and "5%" in runbook
