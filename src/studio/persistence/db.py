"""Database access (design sections 2.1, 2.5 and 2.6, ADR-0004).

* The file ``data_root\\studio.db`` is opened only through the guard: ``authorize`` once, ``revalidate`` before
  every new SQLite connection. SQLite's own ``-wal``/``-shm`` files are outside the guard (a stated limit).
* Every connection runs ``journal_mode=WAL``, ``synchronous=FULL``, ``foreign_keys=ON`` and a ``busy_timeout``.
  The driver is in autocommit mode (``isolation_level=None``); writing transactions are ``BEGIN IMMEDIATE``.
* A database whose schema revision is unknown to this code (newer) is refused at open.
* Before every migration an online backup goes to ``data_root\\backups`` (``sqlite3.Connection.backup``).
* ``arm_crash_after(k)`` is the crash-injection hook (design section 10): the transaction is aborted right after
  its k-th INSERT/UPDATE/DELETE.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.pool import NullPool

from studio.config.guard import Authorization, FsProbe, authorize, revalidate
from studio.config.scopes import AccessPolicy, FsOp
from studio.persistence.clock import Clock
from studio.persistence.ids import IdFactory

DB_NAME = "studio.db"
BACKUP_DIR = "backups"
DEFAULT_BUSY_TIMEOUT_MS = 5000
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class SchemaTooNewError(RuntimeError):
    """The database carries a revision this code does not know: refuse to touch it (design section 2.5)."""


class SchemaBehindError(RuntimeError):
    """The database needs ``upgrade`` before it can be used."""


class InjectedCrash(RuntimeError):
    """Raised by the crash-injection hook; never by production code."""


class SchemaStatus(StrEnum):
    EMPTY = "empty"  # no alembic revision yet
    BEHIND = "behind"
    CURRENT = "current"
    NEWER = "newer"


@dataclass(frozen=True)
class UpgradeResult:
    backup_path: Path
    from_revision: str | None
    to_revision: str


@dataclass
class Tx:
    """One transaction and the services the repositories need. ``now`` is read once per transaction."""

    conn: Connection
    now: datetime
    ids: IdFactory
    clock_step_tolerance_s: float
    boot_id: str | None
    actor: str
    writable: bool


def _script_directory() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(config)


def code_revision() -> str:
    head = _script_directory().get_current_head()
    assert head is not None
    return head


def _stored_revision(conn: Connection) -> str | None:
    return MigrationContext.configure(conn).get_current_revision()


class Database:
    def __init__(
        self,
        *,
        engine: Engine,
        policy: AccessPolicy,
        data_root: Path,
        db_path: Path,
        clock: Clock,
        ids: IdFactory,
        clock_step_tolerance_s: float,
        probe: FsProbe | None,
    ) -> None:
        self.engine = engine
        self.policy = policy
        self.data_root = data_root
        self.db_path = db_path
        self.clock = clock
        self.ids = ids
        self.clock_step_tolerance_s = clock_step_tolerance_s
        self._probe = probe
        self._crash_at: int | None = None
        self.write_count = 0
        event.listen(engine, "after_cursor_execute", self._after_execute)

    # ---- crash injection ------------------------------------------------------------------------

    def arm_crash_after(self, k: int) -> None:
        """Abort the transaction after its ``k``-th write statement (counting from now)."""
        if k < 1:
            raise ValueError("k must be >= 1")
        self.write_count = 0
        self._crash_at = k

    def disarm_crash(self) -> None:
        self._crash_at = None

    def _after_execute(
        self,
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        many: bool,
    ) -> None:
        head = statement.lstrip()[:7].upper()
        if head.startswith(("INSERT", "UPDATE", "DELETE")):
            self.write_count += 1
            if self._crash_at is not None and self.write_count >= self._crash_at:
                self._crash_at = None
                raise InjectedCrash(f"crash injected after write {self.write_count}")

    # ---- transactions ---------------------------------------------------------------------------

    @contextmanager
    def write(self, *, boot_id: str | None = None, actor: str = "studio") -> Iterator[Tx]:
        """A ``BEGIN IMMEDIATE`` transaction: commit on success, roll back on any exception."""
        conn = self.engine.connect()
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            tx = Tx(
                conn, self.clock.now(), self.ids, self.clock_step_tolerance_s, boot_id, actor, True
            )
            yield tx
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[Tx]:
        """A deferred read transaction (one consistent snapshot)."""
        conn = self.engine.connect()
        try:
            conn.exec_driver_sql("BEGIN")
            yield Tx(
                conn, self.clock.now(), self.ids, self.clock_step_tolerance_s, None, "read", False
            )
        finally:
            conn.rollback()
            conn.close()

    def close(self) -> None:
        self.engine.dispose()

    # ---- schema ---------------------------------------------------------------------------------

    def stored_revision(self) -> str | None:
        with self.read() as tx:
            return _stored_revision(tx.conn)

    def schema_status(self) -> SchemaStatus:
        stored = self.stored_revision()
        script = _script_directory()
        if stored is None:
            return SchemaStatus.EMPTY
        try:
            script.get_revision(stored)
        except Exception:  # noqa: BLE001 - alembic raises several types for an unknown revision
            return SchemaStatus.NEWER
        return SchemaStatus.CURRENT if stored == code_revision() else SchemaStatus.BEHIND

    def require_current(self) -> None:
        status = self.schema_status()
        if status is SchemaStatus.NEWER:
            raise SchemaTooNewError(f"{self.db_path}: schema newer than this code")
        if status is not SchemaStatus.CURRENT:
            raise SchemaBehindError(f"{self.db_path}: schema is {status.value}; run the upgrade")

    def backup(self, from_revision: str | None) -> Path:
        """Online backup of the database to ``data_root\\backups`` through the guard."""
        folder = authorize(self.policy, self.data_root / BACKUP_DIR, FsOp.WRITE, probe=self._probe)
        folder.path.mkdir(parents=True, exist_ok=True)
        stamp = self.clock.now().astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target = authorize(
            self.policy,
            self.data_root / BACKUP_DIR / f"studio-{stamp}-{from_revision or 'empty'}.db",
            FsOp.WRITE,
            probe=self._probe,
        ).path
        # The source is opened through the engine, so ``revalidate`` and the pragmas apply (design 2.6).
        source = self.engine.raw_connection()
        try:
            driver: sqlite3.Connection = source.driver_connection  # type: ignore[assignment]
            destination = sqlite3.connect(target)
            try:
                driver.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        return target

    def upgrade(self) -> UpgradeResult:
        """Back up, then run the Alembic revisions up to the head in one ``BEGIN IMMEDIATE`` transaction."""
        status = self.schema_status()
        if status is SchemaStatus.NEWER:
            raise SchemaTooNewError(
                f"{self.db_path}: schema newer than this code; refusing to migrate"
            )
        from_revision = self.stored_revision()
        backup_path = self.backup(from_revision)
        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS_DIR))
        with self.write(actor="migration") as tx:
            config.attributes["connection"] = tx.conn
            command.upgrade(config, "head")
        return UpgradeResult(backup_path, from_revision, code_revision())


def open_database(
    policy: AccessPolicy,
    data_root: Path,
    *,
    clock: Clock,
    ids: IdFactory,
    clock_step_tolerance_s: float,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    probe: FsProbe | None = None,
) -> Database:
    """Open ``data_root\\studio.db`` through the guard and refuse a schema newer than this code.

    ``clock_step_tolerance_s`` is an explicit parameter (ruling R-40): the setting is added by slice S2 and wired
    by a later slice. A missing database file is created empty; ``Database.upgrade`` creates the tables."""
    if clock_step_tolerance_s < 0:
        raise ValueError("clock_step_tolerance_s must be >= 0")
    folder = authorize(policy, data_root, FsOp.WRITE, probe=probe)
    folder.path.mkdir(parents=True, exist_ok=True)
    auth: Authorization = authorize(policy, data_root / DB_NAME, FsOp.WRITE, probe=probe)

    def connect() -> sqlite3.Connection:
        fresh = revalidate(policy, auth, probe=probe)
        conn = sqlite3.connect(
            fresh.path,
            timeout=busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
    db = Database(
        engine=engine,
        policy=policy,
        data_root=data_root,
        db_path=auth.path,
        clock=clock,
        ids=ids,
        clock_step_tolerance_s=clock_step_tolerance_s,
        probe=probe,
    )
    if db.schema_status() is SchemaStatus.NEWER:
        db.close()
        raise SchemaTooNewError(f"{auth.path}: schema newer than this code; refusing to open")
    return db


__all__ = [
    "Database",
    "InjectedCrash",
    "SchemaBehindError",
    "SchemaStatus",
    "SchemaTooNewError",
    "Tx",
    "UpgradeResult",
    "code_revision",
    "open_database",
]
