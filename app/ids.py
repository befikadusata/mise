"""ULIDs and canonical hashing.

ULIDs rather than UUIDs because run IDs are read by humans in a dashboard and
sorted by time constantly; lexicographic order matching creation order is worth
more here than the extra entropy. No dependency needed — it is 20 lines.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(out))


def ulid() -> str:
    """26-char Crockford base32: 48-bit timestamp + 80 bits of randomness."""
    ms = int(time.time() * 1000)
    return _encode(ms, 10) + _encode(int.from_bytes(os.urandom(10), "big"), 16)


def now_iso() -> str:
    """ISO-8601 UTC, second precision, always suffixed Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(value) -> str:
    """Stable serialisation — the input to every hash we take.

    Sorted keys and no incidental whitespace, so the same logical inputs always
    produce the same idempotency key regardless of dict ordering.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")  # domain separator, so ("a","bc") != ("ab","c")
    return digest.hexdigest()


def event_key(workflow: str, source: str, source_event_id: str | None, payload: dict) -> str:
    """The run-level dedupe key.

    Falls back to hashing the payload when the source gives us no stable event
    ID — a coarser guarantee, but a genuine duplicate submission of an identical
    form collapsing to one run is the behaviour we want anyway.

    **The workflow is part of the key**, because "we have already processed this
    submission" is a claim about a submission *to something*. Without it, a
    client intake and an employee intake that happen to share an event ID
    collapse into one run, and the second one is reported as a duplicate of a
    workflow it has nothing to do with — found by running two demos in the same
    second, which is exactly how it would be found in production.
    """
    if source_event_id:
        return sha256_hex(workflow, source, source_event_id)
    return sha256_hex(workflow, source, canonical_json(payload))


def idempotency_key(run_id: str, step_key: str, rendered_inputs: dict) -> str:
    """Deterministic in all three components, so attempt 1 and attempt 4 of the
    same step produce the same key."""
    return sha256_hex(run_id, step_key, canonical_json(rendered_inputs))
