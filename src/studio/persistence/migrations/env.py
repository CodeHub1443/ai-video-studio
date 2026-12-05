"""Alembic environment, driven from code (ruling R-39): ``studio.persistence.db.Database.upgrade`` builds the
``Config`` and hands in the open connection through ``config.attributes["connection"]``. There is no
``alembic.ini`` and no root ``migrations/`` folder. The caller owns the transaction (BEGIN IMMEDIATE ... COMMIT),
so the DDL and the version row commit together."""

from __future__ import annotations

from alembic import context

config = context.config
connection = config.attributes.get("connection")
if connection is None:
    raise RuntimeError("run migrations through studio.persistence.db.Database.upgrade")

context.configure(connection=connection, target_metadata=None, transaction_per_migration=False)
with context.begin_transaction():
    context.run_migrations()
