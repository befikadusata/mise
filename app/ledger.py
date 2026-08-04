"""The idempotency ledger: what we have already created, keyed deterministically.

None of the three write APIs Mise calls accept an idempotency key. Monday
documents no dedupe mechanism for `create_item`, Drive happily allows two
folders with the same name in the same parent, and Slack only helps by accident.
So the guarantee is built here instead.

The lookup lives in the worker rather than in each adapter on purpose: an
adapter that forgets to check is an adapter that creates duplicates, and "every
author remembers" is not a mechanism. Only actions that actually created
something write a ref, so non-creating actions (posting a message, scheduling a
sequence) never hit and are simply re-executed on replay — which is correct,
because re-posting is cheap and re-provisioning is not.

See docs/05-reliability.md#level-2--step-level-idempotency.
"""

from __future__ import annotations

import json
import sqlite3

from . import db
from .ids import now_iso


def get(idempotency_key: str) -> dict | None:
    """The remote object a previous attempt of this exact step created."""
    row = db.query_one(
        "SELECT * FROM remote_refs WHERE idempotency_key = ?", (idempotency_key,)
    )
    if not row:
        return None
    return {
        "remote_id": row["remote_id"],
        "adapter": row["adapter"],
        "resource_type": row["resource_type"],
        "output": json.loads(row["output_json"]) if row["output_json"] else {},
        "created_at": row["created_at"],
    }


def record(
    conn: sqlite3.Connection,
    idempotency_key: str,
    *,
    adapter: str,
    resource_type: str,
    remote_id: str,
    output: dict,
) -> None:
    """Write a ref inside the caller's transaction.

    It takes a connection rather than opening its own because the ledger write
    and the step status update must commit together: a crash between them is
    precisely the gap that would let a replay create a second board.
    """
    conn.execute(
        """
        INSERT INTO remote_refs
            (idempotency_key, adapter, resource_type, remote_id, output_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (idempotency_key) DO NOTHING
        """,
        (
            idempotency_key,
            adapter,
            resource_type or "unknown",
            remote_id,
            json.dumps(output, default=str),
            now_iso(),
        ),
    )
