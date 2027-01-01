"""Regional admission for an existing hosted checkout, from page creation through reconciliation."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.data_regions import DataRegions, SINGLE_REGION
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import checkouts, payment_providers
from apps.worker import main as worker
from . import test_billing_online_payment as online
from . import test_organisation_isolation as isolation
from .clock_support import freeze_clock
from .test_score_check_regions import assign

provider = online.provider
tenants = isolation.tenants
runtime = isolation.runtime

TARGET = payment_providers.PROVIDERS["moyasar"].BASE
REMOTE = "private-south"
BLOCKED = "INCOMPATIBLE_DATA_REGION"
REFRESH = "/api/billing/checkout/refresh"


def registry(approved=True):
    target = {"kind": "payment", "target": TARGET}
    return DataRegions(storage="default", rows=[
        {"key": "default", "providers": [target] if approved else []},
        {"key": REMOTE, "providers": [] if approved else [target]},
    ])


def test_payment_targets_match_the_actual_registered_api_including_its_version(monkeypatch):
    assert SINGLE_REGION.permits_provider("payment", TARGET)
    assert not DataRegions(storage="default", rows=[{"key": "default"}]).permits_provider("payment", TARGET)
    assert not registry(False).permits_provider("payment", TARGET)
    approved = registry()
    assert TARGET not in repr(approved)
    assert approved.permits_provider("payment", TARGET)
    for target in (TARGET.upper(), TARGET + "/", TARGET + "/invoices", TARGET + "0"):
        assert not approved.permits_provider("payment", target)
    db = Mock(info={"rota_organisation_id": "owner"})
    db.execute.return_value.one_or_none.return_value = SimpleNamespace(data_region=None)
    assert checkouts.require_payment_provider(db, "owner", "moyasar", approved) is payment_providers.Moyasar
    monkeypatch.setattr(payment_providers.Moyasar, "BASE", "https://private.example.test/v2")
    with pytest.raises(Problem) as exc:
        checkouts.require_payment_provider(db, "owner", "moyasar", approved)
    assert exc.value.code == BLOCKED and "private" not in str(exc.value)


@pytest.mark.parametrize("target", [
    "moyasar", "https://*.example.test", "https://private.example.test", TARGET + "/",
    TARGET + "?key=secret", TARGET + "#secret", TARGET.replace("://", "://secret@"),
])
def test_bad_payment_targets_fail_startup_without_disclosing_credentials(monkeypatch, target):
    monkeypatch.setenv("ROTA_STORAGE_REGION", "north")
    monkeypatch.setenv("ROTA_DATA_REGIONS", json.dumps([
        {"key": "north", "providers": [{"kind": "payment", "target": target}]},
    ]))
    with pytest.raises(RuntimeError, match="invalid row 1") as exc:
        DataRegions.from_env()
    assert all(value not in str(exc.value) for value in (target, "secret", "private"))


def test_missing_or_unbound_owner_and_unknown_adapter_are_never_legacy_defaults():
    db = Mock(info={"rota_organisation_id": "owner"})
    row = db.execute.return_value.one_or_none
    for bound, current, name in (
        ("other", SimpleNamespace(data_region=None), "moyasar"),
        (None, SimpleNamespace(data_region=None), "moyasar"),
        ("owner", None, "moyasar"),
        ("owner", SimpleNamespace(data_region=REMOTE), "moyasar"),
        ("owner", SimpleNamespace(data_region=None), "unknown"),
    ):
        db.info["rota_organisation_id"] = bound
        row.return_value = current
        with pytest.raises(Problem) as exc:
            checkouts.require_payment_provider(db, "owner", name, SINGLE_REGION)
        assert (exc.value.status, exc.value.code, exc.value.details) == (409, BLOCKED, None)


def test_only_a_current_preparation_can_use_the_key_and_the_transaction_ends_before_sending(monkeypatch):
    now = freeze_clock(monkeypatch)
    db = Mock(info={"rota_organisation_id": "owner"})
    db.scalar.return_value = SimpleNamespace(provider="moyasar", live=False, enabled=True, revision=2)
    db.execute.return_value.one_or_none.return_value = SimpleNamespace(data_region="default")
    settings = SimpleNamespace(deployment="test", environment="test", data_regions=registry())
    request = payment_providers.PageRequest(50, "SAR", "Synthetic balance", "back", "back", "notice", "expiry")
    prepared = checkouts.Prepared("owner", "dept", "moyasar", False, 2, "private-token", request, now + checkouts.PAGE_LIFE)
    active = []

    @contextmanager
    def read(engine):
        active.append(db)
        try:
            yield db
        finally:
            active.pop()

    def send(*args, **kwargs):
        assert not active
        return fake.request(*args, **kwargs)

    fake = online.FakeMoyasar()
    decrypt = Mock(return_value=online.KEY)
    monkeypatch.setattr(checkouts, "transaction", read)
    monkeypatch.setattr(checkouts, "bind_organisation", Mock())
    monkeypatch.setattr(checkouts, "_key", decrypt)
    monkeypatch.setattr(payment_providers.httpx, "request", send)
    for stale, code in (
        (replace(prepared, revision=1), "PAYMENT_PROVIDER_OFF"),
        (replace(prepared, live=True), "PAYMENT_PROVIDER_OFF"),
        (replace(prepared, expires_at=now), "PAYMENT_PAGE_EXPIRED"),
    ):
        with pytest.raises(Problem) as exc:
            checkouts.open_page(None, stale, settings)
        assert exc.value.code == code
    settings.data_regions = registry(False)
    with pytest.raises(Problem) as exc:
        checkouts.open_page(None, prepared, settings)
    assert exc.value.code == BLOCKED
    decrypt.assert_not_called()
    assert not fake.asked
    settings.data_regions = registry()
    page = checkouts.open_page(None, prepared, settings)
    assert page.url == fake.pages[page.reference]["url"]
    assert fake.asked == [("POST", TARGET + "/invoices")]
    decrypt.assert_called_once()


def policy(h, approved):
    object.__setattr__(h.settings, "data_regions", registry(approved))


def denied(reply, *markers):
    assert reply["error"] == {
        "code": BLOCKED, "message": "This deployment cannot use online payment for this organisation", "details": None,
    }
    assert "url" not in reply
    assert all(value not in str(reply) for value in (TARGET, REMOTE, online.KEY, *markers))


def run_worker(h):
    engine = getattr(h, "worker_engine", h.app.state.engine)
    worker._invoices_issued.pop(engine, None)
    worker.issue_invoices(engine, h.settings)


@pytest.mark.parametrize("deny_owner", [True, False])
def test_refusal_precedes_decryption_reuse_refresh_worker_and_notice(h, provider, monkeypatch, caplog, deny_owner):
    owed = online.owing(h)
    online.connect(h)

    def configure(allow):
        policy(h, allow or deny_owner)
        assign(h, REMOTE if deny_owner and not allow else None)

    configure(False)
    with monkeypatch.context() as guard:
        guard.setattr(checkouts, "_key", Mock(side_effect=AssertionError("read a denied key")))
        denied(online.open_page(h, 409))
    assert not provider.asked and not online.account(h)["checkout_open"]
    configure(True)
    url = online.open_page(h)["url"]
    assert online.open_page(h)["url"] == url
    page, = provider.pages.values()
    provider.pay(page)
    token = page["callback_url"].split("/")[-1]
    configure(False)
    with monkeypatch.context() as guard:
        decrypt = Mock(side_effect=AssertionError("read a denied key"))
        guard.setattr(checkouts, "_key", decrypt)
        denied(online.open_page(h, 409), url, token)
        refresh = h.client("billing").post(REFRESH)
        assert refresh.status_code == 409
        denied(refresh.json(), url, token)
        refused = online.notify(h, page)
        assert refused.status_code == 409
        denied(refused.json(), url, token)
        unknown = {"callback_url": page["callback_url"].removesuffix(token) + "unknown"}
        assert online.notify(h, unknown).status_code == 404
        run_worker(h)
        decrypt.assert_not_called()
    failed, = [record for record in caplog.records if record.getMessage() == "payment_sync_failed"]
    assert failed.error_code == BLOCKED and failed.organisation_id == h.seed["organisation_id"]
    assert all(value not in str(vars(failed)) for value in (TARGET, REMOTE, online.KEY, url, token))
    assert len(provider.asked) == 1
    account = online.account(h)
    assert account["checkout_open"] and account["payments"] == [] and account["balance_minor"] == owed
    configure(True)
    assert online.notify(h, page).status_code == 204
    configure(False)
    assert online.notify(h, page).status_code == 204
    assert len(provider.asked) == 2 and len(online.account(h)["payments"]) == 1


def test_assignment_and_provider_are_rechecked_after_preparation_and_before_returning_a_page(h, provider, monkeypatch):
    online.owing(h)
    online.connect(h)
    policy(h, True)
    open_page = checkouts.open_page

    def revoke_before_send(engine, prepared, settings):
        assert not hasattr(prepared, "key") and prepared.token not in repr(prepared)
        assign(h, REMOTE)
        return open_page(engine, prepared, settings)

    with monkeypatch.context() as guard:
        guard.setattr(checkouts, "open_page", revoke_before_send)
        denied(online.open_page(h, 409))
    assert not provider.asked
    assign(h, "default")

    def revoke_during_send(*args, **kwargs):
        response = provider.request(*args, **kwargs)
        policy(h, False)
        return response

    monkeypatch.setattr(payment_providers.httpx, "request", revoke_during_send)
    reply = online.open_page(h, 409)
    page, = provider.pages.values()
    denied(reply, page["url"], page["callback_url"])
    assert not online.account(h)["checkout_open"]


def test_paid_answer_is_applied_once_but_next_lookup_requires_fresh_approval(h, provider, monkeypatch):
    online.owing(h)
    online.connect(h)
    policy(h, True)
    online.open_page(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).expires_at = m.now() - timedelta(hours=1)
    online.open_page(h)
    for page in provider.pages.values():
        provider.pay(page)
    provider.asked.clear()
    active = []

    @contextmanager
    def tracked(*args, **kwargs):
        with transaction(*args, **kwargs) as db:
            active.append(db)
            try:
                yield db
            finally:
                active.pop()

    def revoke_during_lookup(*args, **kwargs):
        assert not active
        reply = provider.request(*args, **kwargs)
        assign(h, REMOTE)
        return reply

    with monkeypatch.context() as guard:
        guard.setattr(checkouts, "transaction", tracked)
        guard.setattr(payment_providers.httpx, "request", revoke_during_lookup)
        reply = h.client("billing").post(REFRESH)
        assert reply.status_code == 409
        denied(reply.json())
    assert len(provider.asked) == 1 and len(online.account(h)["payments"]) == 1
    assign(h, None)
    assert h.client("billing").post(REFRESH).json() == {"received": 1}
    assert h.client("billing").post(REFRESH).json() == {"received": 0}
    assert len(set(provider.asked)) == 2 and len(online.account(h)["payments"]) == 2


def test_outage_then_denial_preserves_original_late_window_even_when_new_pages_are_disabled(h, provider, monkeypatch):
    now = freeze_clock(monkeypatch)
    online.owing(h)
    saved = online.connect(h)
    online.open_page(h)
    page, = provider.pages.values()
    online.connect(h, saved["record"]["revision"], secret_key=None, enabled=False)
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).expires_at = now - checkouts.LATE + timedelta(seconds=1)
    provider.down = True
    assert online.notify(h, page).status_code == 502
    provider.down = False
    policy(h, False)
    assert online.notify(h, page).status_code == 409
    freeze_clock(monkeypatch, now + timedelta(seconds=1))
    assert online.notify(h, page).status_code == 204
    policy(h, True)
    run_worker(h)
    assert len(provider.asked) == 2 and not online.account(h)["checkout_open"]


def test_denied_tenant_does_not_block_a_healthy_tenant_or_allow_cross_tenant_callbacks(tenants, monkeypatch):
    h, owner, other, _ = tenants
    fake = online.FakeMoyasar()
    monkeypatch.setattr(payment_providers.httpx, "request", fake.request)
    object.__setattr__(h.settings, online.DATA_KEY_ATTR, "17" * 32)
    policy(h, True)
    online.owing(h)
    online.connect(h)
    online.open_page(h)
    page, = fake.pages.values()
    fake.pay(page)
    local, remote = h.seed["organisation_id"], other["organisation_id"]
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, remote).data_region = REMOTE
        db.add(m.BillingCheckout(organisation_id=remote, provider="moyasar", live=False, token="other",
                                 url="https://pay.example.test/other", reference="other", amount_minor=1,
                                 currency="SAR", expires_at=m.now() + timedelta(hours=1),
                                 opened_by=other["identities"]["b_admin"]))
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, local)
        stale = SimpleNamespace(organisation_id=local, department_id=other["department_id"])
        with pytest.raises(Problem) as exc:
            checkouts.require_payment_provider(db, local, "moyasar", h.settings.data_regions, actor=stale)
        assert exc.value.code == BLOCKED
    wrong = {"callback_url": page["callback_url"].replace(local, remote)}
    assert online.notify(h, wrong).status_code == 404
    worker._payment_lookup_ended[getattr(h, "worker_engine", h.app.state.engine)] = local
    run_worker(h)
    assert fake.asked == [("POST", TARGET + "/invoices"), ("GET", TARGET + "/invoices/" + page["id"])]
    assert online.account(h)["balance_minor"] == 0
    with transaction(owner) as db:
        bind_organisation(db, remote)
        assert db.scalar(select(m.BillingCheckout.closed).where(m.BillingCheckout.organisation_id == remote)) is False
        assert db.scalar(select(m.BillingPayment.id).where(m.BillingPayment.organisation_id == remote)) is None
