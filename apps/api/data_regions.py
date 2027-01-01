"""Deployment-declared storage constraints. These keys never select a database or provider."""
import json
import os

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from packages.contracts.schemas import DataRegion

from .errors import require


class RegionRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: DataRegion
    enabled: StrictBool = True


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
        for index, row in enumerate(self.rows):
            if row.key in keys:
                raise ValueError(f"Duplicate region at row {index + 1}")
            keys.add(row.key)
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
            require(requested == self.storage, "INCOMPATIBLE_DATA_REGION",
                    "This deployment cannot store data in that region", 409)
        return self.storage

    def compatible(self, stored: str | None) -> bool:
        # Only pre-upgrade rows inherit storage. Never reinterpret an explicit assignment.
        return stored is None or stored == self.storage

    def require_download(self, stored: str | None) -> None:
        require(self.compatible(stored), "INCOMPATIBLE_DATA_REGION",
                "This deployment cannot provide downloads for this organisation", 409)

    def describe(self, stored: str | None) -> dict:
        # A stale assignment must neither disclose untrusted text nor hide other organisations in a page.
        if not self.compatible(stored):
            return {"data_region": None, "data_region_constraint": "incompatible"}
        return {"data_region": self.storage, "data_region_constraint": "deployment_storage"}


SINGLE_REGION = DataRegions(storage="default", rows=(RegionRow(key="default"),))


def require_download_region(db, actor, regions: DataRegions) -> None:
    """Use the authenticated organisation in the transaction that prepares the file."""
    from .models import Organisation
    organisation = db.get(Organisation, actor.organisation_id)
    require(organisation is not None, "NOT_FOUND", "Organisation not found", 404)
    regions.require_download(organisation.data_region)
