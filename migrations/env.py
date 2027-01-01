from alembic import context
from sqlalchemy import MetaData, Table
from sqlalchemy.schema import SetTableComment
from apps.api.models import Base
from apps.api.schema import compatibility_note
from migrations import safety, writer

config = context.config
target_metadata = Base.metadata


def record_compatibility(ctx, step, **_):
    """Tell the one release a migration names that it runs on this schema: it does not contain the migration.

    In the migration's own transaction. Without a statement nothing is written: an older note names another schema."""
    if not (step.is_migration and step.is_upgrade):
        return
    release = getattr(step.up_revision.module, 'COMPATIBLE_RELEASE', None)
    if release is None:
        return
    revision = step.up_revision.revision
    if errors := safety.compatibility_errors(context.script, revision):
        raise RuntimeError(f'Refusing migration {revision}: {errors}')
    if ctx.dialect.name == 'postgresql':
        ctx.execute(SetTableComment(Table('alembic_version', MetaData(), comment=compatibility_note(revision, release))))


if context.is_offline_mode():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    from apps.api.db import make_engine
    # Deliberately long: schema changes and backfills can run for minutes, so they take no read statement bound.
    engine = make_engine(config.get_main_option("sqlalchemy.url"), long_statements=True)
    guard = config.attributes.get('migration_guard')
    try:
        with (writer.guarded_connection(engine) if guard else engine.connect()) as connection:
            context.configure(connection=connection, target_metadata=target_metadata, compare_type=True,
                              on_version_apply=record_compatibility)
            with context.begin_transaction():
                if connection.dialect.name == 'postgresql':
                    writer.exclude_writers(connection)
                if guard:
                    guard(context.get_context(), context.run_migrations)
                else:
                    context.run_migrations()
    finally:
        engine.dispose()
