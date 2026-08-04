"""Schema synchronisation.

`CREATE TABLE IF NOT EXISTS` does nothing to a database that already exists, so
this is the path that produces `no such column` for someone who pulled and
restarted against an existing volume. It is also the path most likely to rot
unnoticed, since a fresh clone never exercises it.
"""

from __future__ import annotations

import sqlite3

import pytest

from app import db


def _fresh() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(db._SCHEMA.read_text())
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> dict:
    return db._columns(conn, table)


def test_a_column_missing_from_an_older_database_is_restored():
    conn = _fresh()
    conn.execute("ALTER TABLE steps DROP COLUMN rate_limit_deferrals")
    assert "rate_limit_deferrals" not in _columns(conn, "steps")

    assert db.sync_additive_columns(conn) == ["steps.rate_limit_deferrals"]
    assert "rate_limit_deferrals" in _columns(conn, "steps")


def test_the_restored_column_keeps_its_constraints():
    """A column that comes back as a bare nullable TEXT is not the same column."""
    conn = _fresh()
    conn.execute("ALTER TABLE steps DROP COLUMN rate_limit_deferrals")
    db.sync_additive_columns(conn)

    spec = _columns(conn, "steps")["rate_limit_deferrals"]
    assert spec["type"] == "INTEGER"
    assert spec["notnull"] == 1
    assert spec["dflt_value"] == "0"


def test_syncing_a_current_database_changes_nothing():
    """It has to be a no-op on every boot, not just the one after an upgrade."""
    conn = _fresh()
    assert db.sync_additive_columns(conn) == []
    assert db.sync_additive_columns(conn) == []


def test_schema_sql_is_the_only_place_a_column_is_declared():
    """The drift this design exists to prevent: a column added to schema.sql and
    forgotten in a migration list. There is no list, so it cannot happen — and
    every declared column must arrive without being named anywhere else."""
    conn = _fresh()
    for column in ("rate_limit_deferrals", "error_class", "claimed_by"):
        conn.execute(f"ALTER TABLE steps DROP COLUMN {column}")

    added = db.sync_additive_columns(conn)
    assert set(added) == {
        "steps.rate_limit_deferrals", "steps.error_class", "steps.claimed_by"
    }


def test_a_column_an_index_depends_on_is_added_before_the_index(tmp_path, monkeypatch):
    """An older database missing an indexed column also lacks that index, and
    `CREATE INDEX` fails on the missing column — stopping the schema script
    before the column sync would have run. Ordering, not luck, has to fix that."""
    schema = tmp_path / "schema.sql"
    schema.write_text(
        "CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY, status TEXT, next_at TEXT);\n"
        "CREATE INDEX IF NOT EXISTS idx_t_claimable ON t (status, next_at);\n"
    )
    monkeypatch.setattr(db, "_SCHEMA", schema)

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, status TEXT)")  # the older shape

    db.apply_schema(conn)

    assert "next_at" in _columns(conn, "t")
    indexes = {row["name"] for row in db._rows(conn, "PRAGMA index_list(t)")}
    assert "idx_t_claimable" in indexes


def test_it_refuses_to_silently_drop_a_unique_constraint(tmp_path, monkeypatch):
    """`PRAGMA table_info` does not report uniqueness. Recreating `event_key`
    without its UNIQUE index would turn the webhook dedupe guarantee into a
    coincidence, so this must fail loudly rather than succeed quietly."""
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY, key TEXT UNIQUE);")
    monkeypatch.setattr(db, "_SCHEMA", schema)

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")

    with pytest.raises(RuntimeError, match="UNIQUE"):
        db.sync_additive_columns(conn)


def test_it_refuses_a_not_null_column_with_no_default(tmp_path, monkeypatch):
    """Existing rows would have no value for it — SQLite's own error here is
    obscure, and the fix is a real migration, not a retry."""
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY, owner TEXT NOT NULL);")
    monkeypatch.setattr(db, "_SCHEMA", schema)

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")

    with pytest.raises(RuntimeError, match="NOT NULL"):
        db.sync_additive_columns(conn)


def test_a_brand_new_table_is_left_to_the_schema_script(tmp_path, monkeypatch):
    """Adding a table is `CREATE TABLE IF NOT EXISTS`'s job, not this one's."""
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS brand_new (id TEXT PRIMARY KEY, note TEXT);")
    monkeypatch.setattr(db, "_SCHEMA", schema)

    conn = sqlite3.connect(":memory:")
    assert db.sync_additive_columns(conn) == []
