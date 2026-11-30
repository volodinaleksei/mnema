from logging.config import fileConfig
import sys, os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import engine_from_config, pool
from alembic import context
from mnema.core.db import Base
import mnema.core.models

config = context.config
if config.config_file_name is not None:
    # bez flaga fileConfig glushit uzhe sozdannye prilozheniem loggery
    # (disable_existing_loggers po default True): v-process zapusk (testy,
    # utility) loseval loggery 'mnema.*' molchal'nymi
    fileConfig(config.config_file_name, disable_existing_loggers=False)
config.set_main_option("sqlalchemy.url", os.environ.get("DATABASE_URL", "sqlite:////tmp/alembic_dev.sqlite"))
target_metadata = Base.metadata

def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()

def run_migrations_online():
    connectable = engine_from_config(config.get_section(config.config_ini_section, {}),
                                     prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata,
                          render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
