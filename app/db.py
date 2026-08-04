"""SQLite access layer.

One connection, WAL mode, one writer. See docs/adr/0003-sqlite-and-polling-worker.md
for why this is not Postgres and why that is a deliberate choice rather than a
shortcut.

Calls are synchronous. They are local file reads measured in microseconds, so
blocking the event loop on them costs less than the machinery required to avoid
it — and the resulting code is legible, which for orchestration state matters
more than the last few percent of throughput.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from pathlib import Path

from .config import get_settings

log = logging.getLogger("mise.db")

_SCHEMA = Path(__file__).resolve().parent / "schema.sql"

_conn: sqlite3.Connection | None = None
_write_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is not None:
        return _conn

    path = Path(get_settings().database_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    _conn = conn
    return conn


# ------------------------------------------------------------------- schema


def apply_schema(conn: sqlite3.Connection) -> None:
    """Bring a database up to `schema.sql`, whatever state it starts in."""
    script = _SCHEMA.read_text()
    try:
        conn.executescript(script)
    except sqlite3.OperationalError:
        # An older database can be missing a column that a later `CREATE INDEX`
        # references, which stops the script before it reaches that index — and
        # before the column sync could have fixed it. The tables it did create
        # are already there, so reconcile the columns and run it again.
        sync_additive_columns(conn)
        conn.executescript(script)
    else:
        sync_additive_columns(conn)


def sync_additive_columns(conn: sqlite3.Connection) -> list[str]:
    """Add columns that `schema.sql` declares and this database doesn't have.

    `CREATE TABLE IF NOT EXISTS` silently does nothing to a database that
    already exists, so a column added to the schema after first release never
    appears in a running deployment. The symptom is `no such column` on the next
    query — for someone who pulled and restarted against an existing volume.

    **`schema.sql` is the only place a column is declared.** The reference is
    that file loaded into an in-memory database and compared column by column,
    rather than a hand-maintained list of migrations: a second place to declare
    a column is a second place to forget one, and that drift fails silently.

    Additive only, by construction — it cannot rewrite data, drop a column, or
    change a type, and it refuses anything it cannot express as a plain
    `ALTER TABLE ADD COLUMN`. If a change ever needs more than that, the schema
    has outgrown SQLite-as-a-file and that is a decision to take deliberately
    rather than smuggle in here (docs/03-data-model.md).
    """
    added: list[str] = []
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(_SCHEMA.read_text())

        for table in _table_names(reference):
            have = _columns(conn, table)
            if not have:
                continue  # the table itself is new; executescript just made it
            unique = _unique_columns(reference, table)

            for name, spec in _columns(reference, table).items():
                if name in have:
                    continue
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {_column_ddl(table, name, spec, unique)}"
                )
                added.append(f"{table}.{name}")
    finally:
        reference.close()

    if added:
        # An ops event, not a detail: someone should be able to see from the log
        # that the database they are running was reshaped at boot.
        log.warning("schema: added missing column(s) %s", ", ".join(added))
    return added


def _rows(conn: sqlite3.Connection, sql: str) -> list[sqlite3.Row]:
    """Query with a guaranteed row factory, whatever the caller's connection uses."""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(sql).fetchall()


def _table_names(conn: sqlite3.Connection) -> list[str]:
    return [
        row["name"]
        for row in _rows(
            conn,
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )
    ]


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, sqlite3.Row]:
    return {row["name"]: row for row in _rows(conn, f"PRAGMA table_info({table})")}


def _unique_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Columns carrying a UNIQUE constraint.

    Needed because `PRAGMA table_info` does not report uniqueness, so a
    reconstructed column definition would quietly drop it — and `runs.event_key`
    losing its UNIQUE index would turn the webhook dedupe guarantee into a
    coincidence.
    """
    names: set[str] = set()
    for index in _rows(conn, f"PRAGMA index_list({table})"):
        if not index["unique"]:
            continue
        names.update(row["name"] for row in _rows(conn, f"PRAGMA index_info({index['name']})"))
    return names


def _column_ddl(table: str, name: str, spec: sqlite3.Row, unique: set[str]) -> str:
    """Rebuild a column definition from the reference database.

    Everything this cannot faithfully reproduce raises instead of guessing. A
    constraint silently lost during an automatic migration is worse than a
    process that refuses to start.
    """
    if spec["pk"]:
        raise RuntimeError(
            f"cannot add primary-key column {table}.{name} to an existing database"
        )
    if name in unique:
        raise RuntimeError(
            f"cannot add UNIQUE column {table}.{name} to an existing database — "
            "existing rows may already violate it"
        )
    if spec["notnull"] and spec["dflt_value"] is None:
        raise RuntimeError(
            f"cannot add NOT NULL column {table}.{name} without a default — "
            "existing rows have no value for it"
        )

    parts = [name, spec["type"] or "TEXT"]
    if spec["notnull"]:
        parts.append("NOT NULL")
    if spec["dflt_value"] is not None:
        parts.append(f"DEFAULT {spec['dflt_value']}")
    return " ".join(parts)


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None


# ------------------------------------------------------------------ queries


def query(sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
    return connect().execute(sql, params).fetchall()


def query_one(sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
    return connect().execute(sql, params).fetchone()


def execute(sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
    """Single statement write. Serialised behind the write lock."""
    with _write_lock:
        return connect().execute(sql, params)


@contextlib.contextmanager
def transaction():
    """Multi-statement write.

    The ledger insert and the step status update must land together — a crash
    between them is exactly the gap that would let a replay create a duplicate
    remote object. See docs/05-reliability.md.
    """
    conn = connect()
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
