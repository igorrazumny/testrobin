"""Alembic environment configuration for RunRobin."""

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from backend.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Override sqlalchemy.url from env if set
db_url = os.getenv("DATABASE_URL", config.get_main_option("sqlalchemy.url"))


def run_migrations_offline():
    context.configure(url=db_url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    engine_args = {}
    if db_url.startswith("postgresql"):
        engine_args = dict(pool_pre_ping=True, pool_size=2, max_overflow=0, pool_recycle=1800)
    connectable = create_engine(db_url, **engine_args)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
