"""Persistence core (M0.4 slice S1, ADR-0004, design section 2): the global SQLite database.

Importing this package imports nothing heavy: ``vocab`` and ``records`` are standard library only, so other
packages (for example the calibration module) may use them without SQLAlchemy. The database layer lives in
``db``, ``schema``, ``codec``, ``repos``, ``events`` and ``boot``.
"""
