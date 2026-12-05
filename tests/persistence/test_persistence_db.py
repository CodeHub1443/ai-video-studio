"""Opening, pragmas, migration, backup and the schema-newer refusal (design sections 2.1, 2.5 step 2, 2.6)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine
from tests.persistence.conftest import Env

from studio.config.scopes import AccessDenied
from studio.persistence import schema
from studio.persistence.db import (
    Database,
    SchemaBehindError,
    SchemaStatus,
    SchemaTooNewError,
    code_revision,
    open_database,
)


def test_fresh_database_is_empty_then_upgrade_creates_every_table_and_a_backup(env: Env):
    database = env.open()
    assert database.schema_status() is SchemaStatus.EMPTY
    with pytest.raises(SchemaBehindError):
        database.require_current()
    result = database.upgrade()
    assert result.from_revision is None and result.to_revision == schema.SCHEMA_REVISION
    assert result.backup_path.parent == env.data_root / "backups"
    assert result.backup_path.exists() and result.backup_path.stat().st_size > 0
    assert database.schema_status() is SchemaStatus.CURRENT
    database.require_current()
    with database.read() as tx:
        rows = tx.conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'").all()
    names = {r[0] for r in rows}
    assert set(schema.TABLE_NAMES) <= names and "alembic_version" in names
    assert len(schema.TABLE_NAMES) == 23
    database.close()


def test_a_second_upgrade_changes_nothing_but_still_backs_up(db: Database):
    again = db.upgrade()
    assert again.from_revision == again.to_revision == code_revision()
    assert again.backup_path.exists()


def _normal(sql: str) -> str:
    return " ".join(sql.split())


def test_the_migration_matches_the_declared_schema(db: Database, tmp_path: Path):
    with db.read() as tx:
        migrated = sorted(
            (r[0], r[1], _normal(r[2]))
            for r in tx.conn.exec_driver_sql(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' AND name <> 'alembic_version' AND sql IS NOT NULL"
            )
        )
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    with fresh.begin() as conn:
        schema.create_all(conn)
        declared = sorted(
            (r[0], r[1], _normal(r[2]))
            for r in conn.exec_driver_sql(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
            )
        )
    fresh.dispose()
    assert migrated == declared
    with db.read() as tx:
        diff = compare_metadata(MigrationContext.configure(tx.conn), schema.metadata)
    assert diff == []


def test_pragmas_hold_on_every_connection(db: Database):
    with db.read() as tx:
        pragmas = {
            name: tx.conn.exec_driver_sql(f"PRAGMA {name}").scalar_one()
            for name in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout")
        }
    assert pragmas == {
        "journal_mode": "wal",
        "synchronous": 2,
        "foreign_keys": 1,
        "busy_timeout": 5000,
    }


def test_a_newer_schema_is_refused_at_open_and_not_migrated(env: Env):
    database = env.open()
    database.upgrade()
    with database.write() as tx:
        tx.conn.exec_driver_sql("UPDATE alembic_version SET version_num = 'zz_future_9999'")
    assert database.schema_status() is SchemaStatus.NEWER
    with pytest.raises(SchemaTooNewError):
        database.upgrade()
    database.close()
    with pytest.raises(SchemaTooNewError):
        env.open()


def test_the_database_is_opened_only_inside_an_authorized_scope(env: Env, tmp_path: Path):
    with pytest.raises(AccessDenied):
        open_database(
            env.policy,
            tmp_path / "outside",
            clock=env.clock,
            ids=env.ids,
            clock_step_tolerance_s=2.0,
        )


def test_foreign_keys_are_enforced(db: Database):
    with pytest.raises(Exception, match="FOREIGN KEY"):
        with db.write() as tx:
            tx.conn.exec_driver_sql("INSERT INTO scenes VALUES ('S1', 'missing', 1, 't', '')")


def test_backup_is_a_readable_sqlite_file(db: Database):
    path = db.upgrade().backup_path
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT count(*) FROM alembic_version").fetchone() == (1,)
    finally:
        con.close()
