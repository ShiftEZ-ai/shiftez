"""Tenant-scoped export planning is driven by the canonical ownership inventory."""
from types import SimpleNamespace

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, insert, select

from packages.contracts.tenancy import TABLES
from scripts.organisation_export import (
    OrganisationExportError,
    export_table_names,
    ownership_predicate,
)

ORG_A = "00000000-0000-0000-0000-000000000001"
ORG_B = "00000000-0000-0000-0000-000000000002"


def scoped_metadata():
    metadata = MetaData()
    organisations = Table("organisations", metadata, Column("id", String, primary_key=True))
    Table("accounts", metadata, Column("id", String, primary_key=True))
    departments = Table(
        "departments", metadata, Column("id", String, primary_key=True), Column("organisation_id", String)
    )
    workspaces = Table(
        "workspaces", metadata, Column("id", String, primary_key=True), Column("department_id", String)
    )
    shifts = Table("shifts", metadata, Column("id", String, primary_key=True), Column("workspace_id", String))
    return metadata, organisations, departments, workspaces, shifts


def test_indirect_scope_never_selects_a_different_organisation():
    metadata, organisations, departments, workspaces, shifts = scoped_metadata()
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(organisations), [{"id": ORG_A}, {"id": ORG_B}])
        connection.execute(
            insert(departments),
            [{"id": "dept-a", "organisation_id": ORG_A}, {"id": "dept-b", "organisation_id": ORG_B}],
        )
        connection.execute(
            insert(workspaces),
            [{"id": "workspace-a", "department_id": "dept-a"}, {"id": "workspace-b", "department_id": "dept-b"}],
        )
        connection.execute(
            insert(shifts),
            [{"id": "shift-a", "workspace_id": "workspace-a"}, {"id": "shift-b", "workspace_id": "workspace-b"}],
        )

    predicate = ownership_predicate("shifts", ORG_A, metadata)
    with engine.connect() as connection:
        rows = connection.execute(select(shifts.c.id).where(predicate)).scalars().all()
    assert rows == ["shift-a"]


def test_export_inventory_fails_closed_when_a_table_is_missing():
    tables = dict(__import__("apps.api.models", fromlist=["Base"]).Base.metadata.tables)
    tables.pop("shifts")
    fake_metadata = SimpleNamespace(tables=tables)
    with pytest.raises(OrganisationExportError, match="missing tenancy declarations or tables"):
        export_table_names(fake_metadata)


def test_export_inventory_contains_only_organisation_tables():
    names = export_table_names()
    assert names == tuple(sorted(names))
    assert {"organisations", "departments", "workspaces", "shifts"} <= set(names)
    assert "accounts" not in names


def test_platform_tables_and_noncanonical_ids_are_rejected():
    metadata, *_ = scoped_metadata()
    with pytest.raises(OrganisationExportError, match="platform table"):
        ownership_predicate("accounts", ORG_A, metadata)
    with pytest.raises(OrganisationExportError, match="canonical UUID"):
        ownership_predicate("shifts", "00000000-0000-0000-0000-00000000000A", metadata)


def test_inventory_is_the_single_source_for_export_table_selection():
    assert set(export_table_names()) == {
        name for name, declaration in TABLES.items() if declaration.owner.kind == "organisation"
    }
