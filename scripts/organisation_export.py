"""Build a tenant-scoped export plan from the canonical ownership inventory.

This module deliberately stops at the database boundary. It provides the safe table
selection primitives that an encrypted export/restore job can use without maintaining
a second list of tenant-owned tables. Platform tables are never selected, and a schema
that is not represented in ``packages.contracts.tenancy.TABLES`` fails closed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Select, exists, or_, select
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.schema import MetaData, Table

from apps.api.models import Base
from packages.contracts.tenancy import TABLES, Owner


class OrganisationExportError(ValueError):
    """The export inventory or tenant scope cannot be trusted."""


@dataclass(frozen=True)
class ExportTable:
    """A table and its fail-closed predicate for one organisation."""

    name: str
    table: Table
    predicate: ColumnElement[bool]


def _validate_organisation_id(organisation_id: str) -> str:
    if not isinstance(organisation_id, str):
        raise OrganisationExportError("organisation_id must be a canonical UUID string")
    try:
        parsed = UUID(organisation_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise OrganisationExportError("organisation_id must be a canonical UUID string") from exc
    if str(parsed) != organisation_id:
        raise OrganisationExportError("organisation_id must be a canonical UUID string")
    return organisation_id


def _metadata_tables(metadata: MetaData) -> dict[str, Table]:
    tables = dict(metadata.tables)
    expected = set(TABLES)
    found = set(tables)
    missing = sorted(expected - found)
    unknown = sorted(found - expected)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing tenancy declarations or tables: {missing}")
        if unknown:
            details.append(f"tables absent from tenancy inventory: {unknown}")
        raise OrganisationExportError("; ".join(details))
    return tables


def _owner_predicate(
    name: str,
    tables: dict[str, Table],
    trail: tuple[str, ...],
    organisation_id: str,
) -> ColumnElement[bool] | None:
    if name in trail:
        raise OrganisationExportError(f"circular ownership through {' -> '.join((*trail, name))}")
    declaration = TABLES[name]
    owner: Owner = declaration.owner
    table = tables[name]
    if owner.kind == "platform":
        return None
    if owner.scope:
        key = owner.scope
        if key not in table.c:
            raise OrganisationExportError(f"{name}: ownership scope column {key!r} is missing")
        return table.c[key] == organisation_id
    if not owner.parents:
        raise OrganisationExportError(f"{name}: organisation ownership has no scope or parent")
    links: list[ColumnElement[bool]] = []
    for column_name, parent_name in owner.parents:
        if column_name not in table.c:
            raise OrganisationExportError(f"{name}: ownership link {column_name!r} is missing")
        parent = tables.get(parent_name)
        if parent is None:
            raise OrganisationExportError(f"{name}: ownership parent {parent_name!r} is missing")
        parent_predicate = _owner_predicate(parent_name, tables, (*trail, name), organisation_id)
        if parent_predicate is None:
            raise OrganisationExportError(f"{name}: organisation row cannot be owned through platform table {parent_name}")
        if "id" not in parent.c:
            raise OrganisationExportError(f"{parent_name}: ownership parent has no id column")
        links.append(
            exists(
                select(1)
                .select_from(parent)
                .where(parent.c.id == table.c[column_name], parent_predicate)
            )
        )
    return or_(*links)


def ownership_predicate(
    table_name: str,
    organisation_id: str,
    metadata: MetaData = Base.metadata,
) -> ColumnElement[bool]:
    """Return a SQLAlchemy predicate that selects only one organisation's rows.

    The predicate follows every declared parent path, including rows several levels
    below a department. A platform table has no predicate and therefore cannot be
    exported through this API.
    """
    organisation_id = _validate_organisation_id(organisation_id)
    tables = dict(metadata.tables)
    if table_name not in TABLES or table_name not in tables:
        raise OrganisationExportError(f"unknown export table {table_name!r}")
    owner = TABLES[table_name].owner
    if owner.kind != "organisation":
        raise OrganisationExportError(f"platform table {table_name!r} is not organisation export data")
    predicate = _owner_predicate(table_name, tables, (), organisation_id)
    if predicate is None:
        raise OrganisationExportError(f"platform table {table_name!r} is not organisation export data")
    return predicate


def export_table_names(metadata: MetaData = Base.metadata) -> tuple[str, ...]:
    """Validate the inventory and return all organisation-owned tables.

    This check is intentionally strict. Adding a model or migration without adding
    its ownership declaration makes an export unavailable instead of silently
    omitting data.
    """
    tables = _metadata_tables(metadata)
    return tuple(sorted(name for name in tables if TABLES[name].owner.kind == "organisation"))


def export_tables(
    organisation_id: str,
    metadata: MetaData = Base.metadata,
) -> tuple[ExportTable, ...]:
    """Return deterministic, tenant-scoped table selections for an export job."""
    _validate_organisation_id(organisation_id)
    tables = _metadata_tables(metadata)
    return tuple(
        ExportTable(name, tables[name], ownership_predicate(name, organisation_id, metadata))
        for name in export_table_names(metadata)
    )


def scoped_statements(
    organisation_id: str,
    metadata: MetaData = Base.metadata,
) -> tuple[Select[Any], ...]:
    """Return read-only SELECT statements for every organisation-owned table."""
    statements: list[Select[Any]] = []
    for item in export_tables(organisation_id, metadata):
        statement = select(item.table).where(item.predicate)
        if item.table.primary_key.columns:
            statement = statement.order_by(*item.table.primary_key.columns)
        statements.append(statement)
    return tuple(statements)
