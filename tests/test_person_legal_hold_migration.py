"""The legal-hold migration keeps existing and new people unheld by default."""

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_person_legal_hold_upgrade_preserves_false_for_existing_people():
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    people = sa.Table("people", metadata, sa.Column("id", sa.String, primary_key=True))
    metadata.create_all(engine)
    migration = importlib.import_module("migrations.versions.0191_person_legal_hold")

    try:
        with engine.begin() as db:
            db.execute(people.insert(), {"id": "existing-person"})
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
            upgraded = sa.Table("people", sa.MetaData(), autoload_with=db)
            assert db.scalar(sa.select(upgraded.c.legal_hold).where(upgraded.c.id == "existing-person")) is False
            db.execute(upgraded.insert(), {"id": "new-person"})
            assert db.scalar(sa.select(upgraded.c.legal_hold).where(upgraded.c.id == "new-person")) is False
    finally:
        engine.dispose()
