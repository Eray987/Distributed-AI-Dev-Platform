"""S1-09: engine, sessions and schema initialization from master settings.

Import repositories to initialize the tables. The database address is supplied
by dap.master.config; this module never chooses its own database location.
"""

import logging
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from dap.master.config import get_settings


class Base(DeclarativeBase):
    pass


database_url = make_url(get_settings().database_url)
if database_url.get_backend_name() == "sqlite":
    if database_url.database and database_url.database != ":memory:":
        Path(database_url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(database_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        # The master writes from several threads at once (API requests, the run
        # thread, the queue watcher); without a busy timeout a simultaneous write
        # fails with "database is locked" instead of waiting its short turn.
        cursor.execute("PRAGMA busy_timeout=5000")
        # WAL lets readers (the interface polls every few seconds) work while the
        # run thread writes results and events; the setting persists in the file.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()
else:
    engine = create_engine(database_url)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    """Create missing tables and add missing nullable columns; records are retained."""
    from dap.master.db import models  # noqa: F401  # Register tables before create_all.

    Base.metadata.create_all(engine)
    _add_missing_columns()


def _add_missing_columns() -> None:
    """No migration tool: a column added in a later sprint is added to an older
    data/dap.db with ALTER TABLE. Deleting data/dap.db also works.

    SQLite refuses `ADD COLUMN ... NOT NULL` without a default, so a NOT NULL
    column travels with its server_default (`style` ships with 'modern'); a
    NOT NULL column without a default cannot be added and is skipped with a
    warning instead of breaking the start-up.
    """
    existing = inspect(engine)
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            if not existing.has_table(table.name):
                continue  # create_all already made this one fresh and complete
            present = {column["name"] for column in existing.get_columns(table.name)}
            for column in table.columns:
                if column.name in present:
                    continue
                kind = column.type.compile(dialect=engine.dialect)
                clause = f'"{column.name}" {kind}'
                if not column.nullable:
                    default = column.server_default.arg if column.server_default is not None else None
                    if default is None:
                        logging.warning(
                            "column %s.%s is NOT NULL without a default; "
                            "an old database cannot be migrated - delete data/dap.db",
                            table.name, column.name)
                        continue
                    clause += f" NOT NULL DEFAULT '{default}'"
                logging.info("Adding missing column %s.%s to an older database",
                             table.name, column.name)
                connection.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN {clause}'))
