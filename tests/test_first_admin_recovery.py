"""Regression tests for restricting first administrator recovery when another admin exists."""
from contextlib import closing
from datetime import timedelta
import json
import shutil
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services import access, accounts
from apps.api.services.independence import today
from apps.api.settings import Settings
from packages.contracts.schemas import AccountInvite, INSTALLATION_ADMIN_ROLE, ROLE_NAMES
from scripts import manage


@pytest.fixture(scope="module")
def bootstrapped_template(tmp_path_factory):
    base = tmp_path_factory.mktemp("first-admin-recovery")
    db_path = base / "install.db"
    users_path = base / "users.yml"
    users_path.write_text('{"users": {}}', encoding="utf-8")
    output_dir = base / "bootstrap"
    output_dir.mkdir(mode=0o700)
    output = output_dir / "link"
    settings = Settings(
        environment="test",
        database_url="sqlite:///" + str(db_path),
        public_origin="https://rota.test",
        identity_users_file=str(users_path),
    )
    args = SimpleNamespace(
        organisation="Organisation (test)",
        department="Department (test)",
        timezone="UTC",
        week_start=6,
        output=output,
    )
    invite = AccountInvite(
        username="first-admin",
        email="first-admin@example.test",
        display_name="Administrator (test)",
        roles=["admin", INSTALLATION_ADMIN_ROLE],
        reason="Initialize test installation",
    )
    manage.init_institution(settings, args, invite, set())
    original_link = output.read_text(encoding="utf-8").strip()
    engine = make_engine(settings.database_url, settings=settings)
    try:
        with transaction(engine) as db:
            department = db.scalars(select(m.Department)).one()
            account = db.scalars(select(m.Account)).one()
            original = db.scalars(select(m.AccountLink)).one()
            return SimpleNamespace(
                db_path=db_path,
                users_path=users_path,
                original_link=original_link,
                original_link_id=original.id,
                department_id=department.id,
                organisation_id=department.organisation_id,
                first_admin_id=account.identity_id,
            )
    finally:
        engine.dispose()


@pytest.fixture
def installation(tmp_path, bootstrapped_template):
    db_path = tmp_path / "install.db"
    with closing(sqlite3.connect(bootstrapped_template.db_path)) as source, closing(sqlite3.connect(db_path)) as dest:
        source.backup(dest)
    users_path = tmp_path / "users.yml"
    shutil.copy2(bootstrapped_template.users_path, users_path)
    output_dir = tmp_path / "private"
    output_dir.mkdir(mode=0o700)
    settings = Settings(
        environment="test",
        database_url="sqlite:///" + str(db_path),
        public_origin="https://rota.test",
        identity_users_file=str(users_path),
    )
    engine = make_engine(settings.database_url, settings=settings)

    def reissue(filename, reason="Replace unusable setup link"):
        output = output_dir / filename
        manage.reissue_first_admin(settings, reason, output)
        return output

    env = SimpleNamespace(
        settings=settings,
        engine=engine,
        output_dir=output_dir,
        original_link=bootstrapped_template.original_link,
        original_link_id=bootstrapped_template.original_link_id,
        department_id=bootstrapped_template.department_id,
        organisation_id=bootstrapped_template.organisation_id,
        first_admin_id=bootstrapped_template.first_admin_id,
        reissue=reissue,
    )
    try:
        yield env
    finally:
        engine.dispose()


def add_identity(
    db,
    department_id,
    *,
    subject,
    roles=("admin",),
    issuer=accounts.LOCAL_ISSUER,
    disabled=False,
    managed=True,
    accepted=True,
    starts_on=None,
    ends_on=None,
    revoked=False,
    extra_bindings=(),
):
    day = today(db, department_id)
    row = m.Identity(
        issuer=issuer,
        subject=subject,
        display_name=f"{subject} (test)",
        disabled=disabled,
    )
    db.add(row)
    db.flush()
    if managed:
        db.add(m.Account(
            identity_id=row.id,
            username=subject,
            email=f"{subject}@example.test",
            accepted_at=m.now() if accepted else None,
        ))
    for role in roles:
        db.add(m.RoleBinding(
            department_id=department_id,
            identity_id=row.id,
            role=role,
            starts_on=starts_on if starts_on is not None else day,
            ends_on=ends_on,
            revoked=revoked,
        ))
    for binding_kwargs in extra_bindings:
        db.add(m.RoleBinding(department_id=department_id, identity_id=row.id, **binding_kwargs))
    db.flush()
    return row.id


def assert_recovery_unchanged(installation, filename):
    assert not (installation.output_dir / filename).exists()
    assert list(installation.output_dir.iterdir()) == []
    with transaction(installation.engine) as db:
        links = list(db.scalars(select(m.AccountLink).where(m.AccountLink.identity_id == installation.first_admin_id)))
        assert len(links) == 1
        assert links[0].id == installation.original_link_id
        assert links[0].revoked_at is None and links[0].used_at is None
        resends = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.resend")))
        assert resends == []


def assert_recovery_recorded(installation, output, reason="Replace unusable setup link"):
    assert output.exists() and not (output.stat().st_mode & 0o077)
    replacement = output.read_text(encoding="utf-8").strip()
    assert replacement.startswith("https://rota.test/invite/")
    assert replacement != installation.original_link
    with transaction(installation.engine) as db:
        links = list(db.scalars(
            select(m.AccountLink)
            .where(m.AccountLink.identity_id == installation.first_admin_id)
            .order_by(m.AccountLink.seq)
        ))
        assert len(links) == 2
        original, latest = links
        assert original.id == installation.original_link_id and original.revoked_at is not None
        assert latest.revoked_at is None and latest.used_at is None
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.resend")).one()
        assert event.target_id == installation.first_admin_id
        assert event.reason == reason
        assert event.detail == {"link_id": latest.id, "maintenance": True}
        assert replacement.rsplit("/", 1)[1] not in json.dumps(event.detail)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("managed_open_ended", id="managed-open-ended-admin"),
        pytest.param("managed_time_bounded", id="managed-time-bounded-live-admin"),
        pytest.param("external_oidc", id="external-oidc-admin"),
        pytest.param("revoked_then_live", id="revoked-plus-live-admin-binding"),
    ],
)
def test_first_admin_recovery_refuses_when_another_accepted_enabled_admin_exists(installation, capsys, case):
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        if case == "managed_open_ended":
            add_identity(db, installation.department_id, subject="second-admin", managed=True, accepted=True)
        elif case == "managed_time_bounded":
            add_identity(
                db,
                installation.department_id,
                subject="temporary-admin",
                managed=True,
                accepted=True,
                starts_on=day - timedelta(days=1),
                ends_on=day + timedelta(days=1),
            )
        elif case == "external_oidc":
            add_identity(
                db,
                installation.department_id,
                subject="oidc-admin-subject",
                issuer="https://idp.example.test",
                managed=False,
            )
        else:
            add_identity(
                db,
                installation.department_id,
                subject="regranted-admin",
                managed=True,
                accepted=True,
                revoked=True,
                extra_bindings=({"role": "admin", "starts_on": day, "ends_on": None, "revoked": False},),
            )

    with pytest.raises(RuntimeError) as caught:
        installation.reissue("refused")
    message = str(caught.value)
    assert "another accepted, enabled administrator" in message
    assert "resend the invitation in the app" in message
    assert "Access page" in message
    assert capsys.readouterr().out == ""
    assert_recovery_unchanged(installation, "refused")


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("sole_pending_first_admin", id="sole-pending-first-admin"),
        pytest.param("other_pending_admin", id="other-pending-admin"),
        pytest.param("other_disabled_admin", id="other-disabled-admin"),
        pytest.param("other_revoked_admin", id="other-revoked-admin"),
        pytest.param("other_future_admin", id="other-future-admin"),
        pytest.param("other_expired_admin", id="other-expired-admin"),
        pytest.param("other_non_admin_roles", id="other-non-admin-roles"),
        pytest.param("other_department_admin", id="other-department-admin"),
        pytest.param("system_automation_identity", id="system-automation-identity"),
    ],
)
def test_first_admin_recovery_succeeds_without_another_accepted_enabled_admin(installation, capsys, case):
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        if case == "other_pending_admin":
            add_identity(db, installation.department_id, subject="pending-admin", managed=True, accepted=False)
        elif case == "other_disabled_admin":
            add_identity(db, installation.department_id, subject="disabled-admin", disabled=True, managed=True, accepted=True)
        elif case == "other_revoked_admin":
            add_identity(db, installation.department_id, subject="revoked-admin", revoked=True, managed=True, accepted=True)
        elif case == "other_future_admin":
            add_identity(
                db,
                installation.department_id,
                subject="future-admin",
                starts_on=day + timedelta(days=1),
                managed=True,
                accepted=True,
            )
        elif case == "other_expired_admin":
            add_identity(
                db,
                installation.department_id,
                subject="expired-admin",
                starts_on=day - timedelta(days=2),
                ends_on=day,
                managed=True,
                accepted=True,
            )
        elif case == "other_non_admin_roles":
            non_admin_roles = tuple(role for role in ROLE_NAMES if role != "admin")
            add_identity(db, installation.department_id, subject="non-admin-holder", roles=non_admin_roles, managed=True, accepted=True)
        elif case == "other_department_admin":
            other_department = m.Department(organisation_id=installation.organisation_id, name="Other department (test)")
            db.add(other_department)
            db.flush()
            add_identity(db, other_department.id, subject="foreign-dept-admin", managed=True, accepted=True)
        elif case == "system_automation_identity":
            add_identity(
                db,
                installation.department_id,
                subject="automation-principal",
                issuer=access.SWAP_AUTOMATION_ISSUER,
                disabled=False,
                managed=False,
            )

    output = installation.reissue("recovered")
    assert capsys.readouterr().out == ""
    assert_recovery_recorded(installation, output)


def test_first_admin_recovery_preserves_unverified_bootstrap_check_before_other_admin_check(installation):
    with transaction(installation.engine, write=True) as db:
        add_identity(db, installation.department_id, subject="second-admin", managed=True, accepted=True)
        account = db.scalar(select(m.Account).where(m.Account.identity_id == installation.first_admin_id))
        account.accepted_at = m.now()

    with pytest.raises(RuntimeError, match="No unique pending first administrator"):
        installation.reissue("already-accepted")
    assert not (installation.output_dir / "already-accepted").exists()


def test_first_admin_recovery_locks_candidate_admin_accounts_against_concurrent_acceptance(installation, monkeypatch):
    with transaction(installation.engine, write=True) as db:
        other_id = add_identity(db, installation.department_id, subject="racing-admin", managed=True, accepted=False)

    locked_ids = []
    real_lock = accounts.lock_link_account

    def lock_with_concurrent_acceptance(db, identity_id):
        locked_ids.append(identity_id)
        if identity_id == other_id:
            # Simulate an overlapping accept_link commit completing just before recovery acquires the account lock.
            other_account = db.scalar(select(m.Account).where(m.Account.identity_id == other_id))
            other_account.accepted_at = m.now()
            db.flush()
        return real_lock(db, identity_id)

    monkeypatch.setattr(accounts, "lock_link_account", lock_with_concurrent_acceptance)
    with pytest.raises(RuntimeError, match="resend the invitation in the app"):
        installation.reissue("raced")
    assert locked_ids == [installation.first_admin_id, other_id]
    assert_recovery_unchanged(installation, "raced")


def test_other_admins_keeps_open_ended_default_for_last_admin_guard(installation):
    with transaction(installation.engine, write=True) as db:
        day = today(db, installation.department_id)
        add_identity(
            db,
            installation.department_id,
            subject="temporary-admin",
            starts_on=day - timedelta(days=1),
            ends_on=day + timedelta(days=1),
            managed=True,
            accepted=True,
        )
        assert access.other_admins(db, installation.department_id, installation.first_admin_id) is False
        assert access.other_admins(db, installation.department_id, installation.first_admin_id, permanent=False) is True
