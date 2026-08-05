"""Alembic environment.

The database URL comes from `app.config.get_settings().require_database_url()`,
so env-var resolution lives in exactly one place and Alembic can never fall
back to a default. Running migrations against the wrong database is one of the
worst things this repo can do, so an unresolved URL is a hard failure.
"""

from __future__ import annotations

from logging.config import fileConfig

from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

from alembic import context
from app.config import get_settings

# `alembic <cmd>` must see the same .env that `uv run uvicorn` does, or
# `make migrate` fails for anyone who put DATABASE_URL only in .env.
load_dotenv()

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Escape % for configparser: a base64 password can contain characters that
# configparser would otherwise read as interpolation syntax.
config.set_main_option(
    "sqlalchemy.url", get_settings().require_database_url().replace("%", "%%")
)

# Migrations are hand-written SQL via op.execute(); autogenerate is off.
target_metadata = None


def run_migrations_offline() -> None:
    """Emit migrations as SQL without connecting (`alembic upgrade --sql`)."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations against a live connection."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
