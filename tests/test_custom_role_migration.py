"""Existing built-in roles survive the expansion and nobody gains a custom role during upgrade."""
from alembic import command
from sqlalchemy import inspect, select

from apps.api import models as m
from apps.api.db import make_engine
from scripts.manage import alembic_config
from .migration_support import historical_seed
from .test_data_safety import session_limits_database  # noqa: F401


def test_upgrade_preserves_staff_and_grants_nothing(session_limits_database):  # noqa: F811
    config = alembic_config(session_limits_database)
    command.upgrade(config, "0199_hierarchical_settings")
    engine = make_engine(session_limits_database)
    try:
        query = select(m.RoleBinding.__table__).order_by(m.RoleBinding.id)
        with engine.begin() as db:
            historical_seed(db)
            before = db.execute(query).all()
            assert any(row.role == "staff" for row in before)
        command.upgrade(config, "0220_scoped_custom_roles")
        schema = inspect(engine)
        with engine.connect() as db:
            assert db.execute(query).all() == before
            for table in (m.CustomRole.__table__, m.CustomRoleGrant.__table__):
                assert {col["name"] for col in schema.get_columns(table.name)} == set(table.c.keys())
                assert db.execute(select(table)).all() == []
    finally:
        engine.dispose()
