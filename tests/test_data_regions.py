"""Deployment region policy and public contracts, without database or provider access."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from apps.api.data_regions import require_upload_region
from apps.api.errors import Problem
from apps.api.settings import Settings
from packages.contracts import schemas as s

ROWS = '[{"key":"north-1"},{"key":"south-2"},{"key":"retired","enabled":false}]'


@pytest.fixture
def configure(monkeypatch):
    def load(storage=None, rows=None):
        for key, value in (("ROTA_STORAGE_REGION", storage), ("ROTA_DATA_REGIONS", rows)):
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        return Settings.from_env().data_regions

    return load


def test_startup_rejects_an_unvalidated_registry():
    with pytest.raises(RuntimeError, match="validated deployment region registry"):
        Settings(data_regions={}).check()


def test_single_region_default_and_existing_organisations(configure):
    regions = configure()
    assert regions.assign(None) == regions.assign("default") == "default"
    assert regions.describe(None) == {"data_region": "default", "data_region_constraint": "deployment_storage"}
    regions = configure("north-1", ROWS)
    assert regions.assign(None) == regions.assign("north-1") == "north-1"
    assert regions.describe(None) == regions.describe("north-1") == {
        "data_region": "north-1", "data_region_constraint": "deployment_storage",
    }
    for stale in ("default", "south-2", "retired", "", "private.invalid"):
        assert regions.describe(stale) == {"data_region": None, "data_region_constraint": "incompatible"}


def test_downloads_follow_the_loaded_storage_policy_without_disclosing_keys(configure):
    regions = configure("north-1", ROWS)
    regions.require_download(None)
    regions.require_download("north-1")
    for stored in ("south-2", "retired", "default", "", "private.invalid"):
        with pytest.raises(Problem) as caught:
            regions.require_download(stored)
        error = caught.value
        assert (error.status, error.code, error.details) == (409, "INCOMPATIBLE_DATA_REGION", None)
        assert error.message == "This deployment cannot provide downloads for this organisation"


def test_upload_requires_a_current_owner_and_a_matching_transaction(configure):
    regions = configure("north-1", ROWS)
    actor = SimpleNamespace(organisation_id="bound", department_id="department")
    db = Mock(info={"rota_organisation_id": "bound"})
    row = db.execute.return_value.one_or_none
    for stored in ("north-1", None):
        row.return_value = SimpleNamespace(data_region=stored)
        require_upload_region(db, actor, regions)
    for stored in ("south-2", "retired", "default", "", "private.invalid"):
        row.return_value = SimpleNamespace(data_region=stored)
        with pytest.raises(Problem) as caught:
            require_upload_region(db, actor, regions, writing=True)
        error = caught.value
        assert (error.status, error.code, error.details) == (409, "INCOMPATIBLE_DATA_REGION", None)
        assert error.message == "This deployment cannot accept uploads for this organisation"
    row.return_value = None
    with pytest.raises(Problem, match="cannot accept uploads"):
        require_upload_region(db, actor, regions)
    row.return_value = SimpleNamespace(data_region=None)
    db.execute.reset_mock()
    for binding in ({}, {"rota_organisation_id": "other"}):
        db.info = binding
        with pytest.raises(Problem, match="cannot accept uploads"):
            require_upload_region(db, actor, regions)
    db.execute.assert_not_called()


def test_github_approval_is_for_one_repository_in_the_storage_region(configure):
    repo = "example/feedback.test_v2"
    assert configure().permits_provider("github", repo)
    assert not configure("default", '[{"key":"default"}]').permits_provider("github", repo)
    regions = configure("north", json.dumps([
        {"key": "north", "providers": [{"kind": "github", "target": repo}]},
        {"key": "south", "providers": [{"kind": "github", "target": "example/other"}]},
    ]))
    assert regions.permits_provider("github", repo.upper())
    for target in (repo + "-extra", "other/feedback.test_v2", "example/other", repo + "/issues"):
        assert not regions.permits_provider("github", target)


@pytest.mark.parametrize("target", [
    "private", "private/*", "private/..", "./private", "private/repo/issues",
    "Private/repo", "https://github.com/private/repo", "private/repo?token=secret",
])
def test_github_targets_require_canonical_repositories_without_echoing_input(configure, target):
    rows = [{"key": "north", "providers": [{"kind": "github", "target": target}]}]
    with pytest.raises(RuntimeError, match="invalid row 1") as caught:
        configure("north", json.dumps(rows))
    assert target not in str(caught.value)


@pytest.mark.parametrize("storage,rows,reason", [
    ("north-1", None, "together"), (None, ROWS, "together"),
    ("", ROWS, "storage key"), ("north-1 ", ROWS, "storage key"),
    ("north-1", "", "JSON array"), ("north-1", "null", "nonempty array"),
    ("north-1", "[]", "nonempty array"), ("north-1", "{}", "nonempty array"),
    ("north-1", '[{"key":"north-1"},{"key":"north-1"}]', "Duplicate region at row 2"),
    ("north-1", '[{"key":"north-1","key":"south-2"}]', "duplicate field"),
    ("north-1", '[{"key":"north-1","enabled":1}]', "invalid row 1"),
    ("north-1", '[{"key":"north-1"},{"key":"secret.invalid"}]', "invalid row 2"),
    ("north-1", '[{"key":"north-1","secret.invalid":"sensitive"}]', "invalid row 1"),
    ("retired", ROWS, "enabled region"), ("unknown", ROWS, "enabled region"),
])
def test_reject_bad_config_without_echoing_values(configure, storage, rows, reason):
    with pytest.raises(RuntimeError, match=reason) as caught:
        configure(storage, rows)
    assert "secret.invalid" not in str(caught.value) and "sensitive" not in str(caught.value)


@pytest.mark.parametrize("key,status,code", [
    ("unknown", 422, "UNKNOWN_DATA_REGION"),
    ("retired", 422, "UNKNOWN_DATA_REGION"),
    ("south-2", 409, "INCOMPATIBLE_DATA_REGION"),
])
def test_only_this_deployments_storage_can_be_assigned(configure, key, status, code):
    with pytest.raises(Problem) as caught:
        configure("north-1", ROWS).assign(key)
    assert (caught.value.status, caught.value.code) == (status, code)


@pytest.mark.parametrize("key", ["", "Upper", "space here", " key", "key ", "key/", "-key", "key-", "a" * 65, 1])
def test_region_key_contract_rejects_noncanonical_keys(key):
    with pytest.raises(ValidationError) as caught:
        s.PlatformOrganisationCreate.model_validate({"data_region": key})
    assert ("data_region",) in [e["loc"] for e in caught.value.errors()]


@pytest.mark.parametrize("payload", [{"data_region": "elsewhere"}, {"settings": {"data_region": "elsewhere"}}])
def test_settings_cannot_relabel_an_organisation(payload):
    with pytest.raises(ValidationError):
        s.OrganisationSettingsInput.model_validate({"reason": "Synthetic change", **payload})
