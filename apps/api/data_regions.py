"""Deployment-declared storage and delivery constraints. Keys never select a database or provider."""
from functools import cached_property
import ipaddress
import json
import os
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from packages.contracts.schemas import M365_CLOUDS, DataRegion, valid_feedback_github_repo

from .errors import require


INCOMPATIBLE_DATA_REGION = "INCOMPATIBLE_DATA_REGION"


def _provider_name(host: str) -> bool:
    return len(host) <= 253 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))


def _score_check_target(endpoint: str) -> str | None:
    """Match the HTTP client's destination, preserving case-sensitive deployment paths and API versions."""
    import httpx
    from .services.score_check_provider import ENDPOINT_SUFFIXES
    try:
        if not endpoint.isascii() or any(c.isspace() or ord(c) < 32 for c in endpoint):
            return None
        parts = urlsplit(endpoint)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or "#" in endpoint or parts.netloc.endswith(":") or parts.port == 0
                or not parts.path.endswith(tuple(ENDPOINT_SUFFIXES.values()))
                or any(segment in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9._~-]+", segment)
                       for segment in parts.path.split("/")[1:])
                or ("?" in endpoint and not re.fullmatch(r"api-version=[a-zA-Z0-9._-]+", parts.query))):
            return None
        if ":" in parts.hostname:
            ipaddress.IPv6Address(parts.hostname)
            if "%" in parts.hostname:
                return None
        elif not _provider_name(parts.hostname):
            return None
        return str(httpx.URL(endpoint))
    except (ValueError, httpx.InvalidURL):
        return None


class DeliveryProvider(BaseModel):
    """An exact delivery destination without credentials."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["smtp", "microsoft", "push", "github", "score_check", "payment"]
    target: str = Field(min_length=1, max_length=512, repr=False)

    @model_validator(mode="after")
    def validate_target(self):
        if self.kind == "payment":
            from .services.payment_providers import PROVIDERS
            if not any(self.target == adapter.BASE for adapter in PROVIDERS.values()):
                raise ValueError("Expected a registered payment API base URL")
            return self
        if self.kind == "score_check":
            if _score_check_target(self.target) != self.target:
                raise ValueError("Expected a canonical Score Check endpoint")
            return self
        if self.kind == "github":
            if self.target != self.target.lower() or not valid_feedback_github_repo(self.target):
                raise ValueError("Expected a lowercase GitHub owner/repository")
            return self
        host = self.target
        if self.kind == "smtp":
            host, _, port = host.partition(":")
            if not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
                raise ValueError("Expected an SMTP host and port")
        elif self.kind == "microsoft":
            cloud, _, host = host.partition("/")
            if cloud not in M365_CLOUDS or host in {"common", "organizations", "consumers"}:
                raise ValueError("Expected a Microsoft cloud and tenant")
        elif "." not in host:
            raise ValueError("Expected a fully qualified Web Push host")
        if not _provider_name(host):
            raise ValueError("Expected a lowercase provider name")
        return self


class RegionRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: DataRegion
    enabled: StrictBool = True
    providers: tuple[DeliveryProvider, ...] = ()


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise RuntimeError("ROTA_DATA_REGIONS has a duplicate field")
    return fields


class DataRegions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    storage: DataRegion
    rows: tuple[RegionRow, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_storage(self):
        keys = set()
        providers = set()
        for index, row in enumerate(self.rows):
            if row.key in keys:
                raise ValueError(f"Duplicate region at row {index + 1}")
            keys.add(row.key)
            for provider in row.providers:
                if provider in providers:
                    raise ValueError(f"Duplicate provider at row {index + 1}")
                providers.add(provider)
        if not any(row.key == self.storage and row.enabled for row in self.rows):
            raise ValueError("Storage must match an enabled region")
        return self

    @classmethod
    def from_env(cls):
        storage = os.getenv("ROTA_STORAGE_REGION")
        raw = os.getenv("ROTA_DATA_REGIONS")
        if storage is None and raw is None:
            return SINGLE_REGION
        if storage is None or raw is None:
            raise RuntimeError("Configure ROTA_STORAGE_REGION and ROTA_DATA_REGIONS together")
        try:
            rows = json.loads(raw, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise RuntimeError("ROTA_DATA_REGIONS must be a JSON array of region rows") from None
        try:
            return cls(storage=storage, rows=rows)
        except ValidationError as exc:
            # Never include a row, an unexpected field name, or an environment value in diagnostics.
            error = exc.errors(include_input=False)[0]
            path = error["loc"]
            if not path:
                reason = error["msg"]
            elif path[0] == "storage":
                reason = "invalid storage key"
            elif len(path) > 1:
                reason = f"invalid row {path[1] + 1} ({error['type']})"
            else:
                reason = "expected a nonempty array"
            raise RuntimeError(f"Invalid ROTA_STORAGE_REGION / ROTA_DATA_REGIONS: {reason}") from None

    def assign(self, requested: str | None) -> str:
        if requested is not None:
            require(any(row.key == requested and row.enabled for row in self.rows),
                    "UNKNOWN_DATA_REGION", "Choose an enabled data region")
            require(requested == self.storage, INCOMPATIBLE_DATA_REGION,
                    "This deployment cannot store data in that region", 409)
        return self.storage

    def compatible(self, stored: str | None) -> bool:
        # Only pre-upgrade rows inherit storage. Never reinterpret an explicit assignment.
        return stored is None or stored == self.storage

    @cached_property
    def _local_providers(self):
        return frozenset((provider.kind, provider.target) for row in self.rows
                         if row.key == self.storage and row.enabled for provider in row.providers)

    def permits_provider(self, kind: str, target: str) -> bool:
        # A configured registry named "default" still requires an explicit declaration.
        if self is SINGLE_REGION:
            return True
        if kind == "payment":
            return (kind, target) in self._local_providers
        if kind == "score_check":
            return (kind, _score_check_target(target)) in self._local_providers
        return target.isascii() and (kind, target.lower()) in self._local_providers

    def require_score_check_endpoint(self, endpoint: str) -> None:
        require(self.permits_provider("score_check", endpoint), INCOMPATIBLE_DATA_REGION,
                "This deployment cannot use this Score Check provider", 409)

    def require_download(self, stored: str | None) -> None:
        require(self.compatible(stored), INCOMPATIBLE_DATA_REGION,
                "This deployment cannot provide downloads for this organisation", 409)

    def describe(self, stored: str | None) -> dict:
        # A stale assignment must neither disclose untrusted text nor hide other organisations in a page.
        if not self.compatible(stored):
            return {"data_region": None, "data_region_constraint": "incompatible"}
        return {"data_region": self.storage, "data_region_constraint": "deployment_storage"}


SINGLE_REGION = DataRegions(storage="default", rows=(RegionRow(key="default"),))


def delivery_regions(db, model):
    """Project the owner with each delivery. A missing owner must not look like a legacy null assignment."""
    from sqlalchemy import select
    from .models import Department, Organisation
    return (select(model, Organisation.id, Organisation.data_region)
            .join_from(model, Department, Department.id == model.department_id)
            .outerjoin(Organisation, Organisation.id == Department.organisation_id)
            .where(Department.organisation_id == db.info["rota_organisation_id"]))


def require_download_region(db, actor, regions: DataRegions) -> None:
    """Use the authenticated organisation in the transaction that prepares the file."""
    from .models import Organisation
    organisation = db.get(Organisation, actor.organisation_id)
    require(organisation is not None, "NOT_FOUND", "Organisation not found", 404)
    regions.require_download(organisation.data_region)


def bound_region(db, organisation_id, *, actor=None, writing=False):
    """Read the bound owner's current assignment, checking department ownership for interactive calls."""
    from sqlalchemy import select
    from .models import Department, Organisation

    bound = db.info.get("rota_organisation_id")
    if not bound or organisation_id != bound or (actor is not None and actor.organisation_id != bound):
        return None
    query = select(Organisation.data_region).where(Organisation.id == bound).execution_options(autoflush=False)
    if actor is not None:
        query = query.join(Department, Department.organisation_id == Organisation.id).where(Department.id == actor.department_id)
    if writing:
        # Hold ownership and assignment stable through the write. Receipt reads can be read-only.
        query = query.with_for_update(read=True)
    return db.execute(query).one_or_none()


def require_upload_region(db, actor, regions: DataRegions, *, writing=False) -> None:
    """Check the department's persisted owner even if the session holds stale ORM objects."""
    owner = bound_region(db, actor.organisation_id, actor=actor, writing=writing)
    # A real row with a null key inherits storage. A missing department or owner cannot.
    require(owner is not None and regions.compatible(owner.data_region), INCOMPATIBLE_DATA_REGION,
            "This deployment cannot accept uploads for this organisation", 409)
