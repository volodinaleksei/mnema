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
    # без флага fileConfig глушит уже созданные приложением логгеры
    # (disable_existing_loggers по умолчанию True): в процессе запуск (тесты,
    # утилиты) ловил логгеры 'mnema.*' молчаливыми
    fileConfig(config.config_file_name, disable_existing_loggers=False)
# Аудит 12.2026: раньше при пустом DATABASE_URL миграции «успешно» применялись
# к одноразовой БД в /tmp — ручной запуск вне compose выглядел успешным на
# неразбитой схеме. Онлайн без DATABASE_URL теперь падает внятной ошибкой;
# оффлайн (генерация SQL) в реальную БД не ходит и работает с sqlite-плейсхолдером.
_url = os.environ.get("DATABASE_URL", "").strip()
if not _url:
    if context.is_offline_mode():
        _url = "sqlite://"
    else:
        raise SystemExit(
            "DATABASE_URL не задан — миграции применять некуда (в контейнере "
            "переменная приходит из .env через compose env_file; на хосте "
            "запуск alembic вслепую запрещён)")
config.set_main_option("sqlalchemy.url", _url)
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
