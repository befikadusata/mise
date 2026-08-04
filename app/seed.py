"""Demo metrics, seeded at boot.

The hosted demo runs on a free web service with no persistent disk, so the
database is empty every time the instance wakes up. A reviewer who opens the
link should find something to generate a report *from* rather than an empty
table and an implicit request to go and populate it.

Two properties keep this from being a liability in a real deployment:

* It seeds *last month*, computed at boot, so the demo never shows a period
  from whenever the repo was written.
* It is a no-op the moment real metrics exist for that period, and it is one
  environment variable away from never running (`SEED_DEMO_DATA=false`).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from . import db
from .config import get_agency_config, get_settings
from .ids import now_iso, ulid

log = logging.getLogger("mise.seed")


def previous_month(today: date | None = None) -> str:
    """'2026-07' — the period a monthly report is written about."""
    # UTC everywhere, like every other timestamp in the system: a seed that
    # picks a different month depending on the container's timezone is a demo
    # that breaks once a month, at midnight, for one person.
    today = today or datetime.now(timezone.utc).date()
    first = today.replace(day=1)
    last_month = first.replace(year=first.year - 1, month=12) if first.month == 1 \
        else first.replace(month=first.month - 1)
    return last_month.strftime("%Y-%m")


def seed_demo_data() -> int:
    """Insert demo metrics for last month. Returns how many rows were written."""
    settings = get_settings()
    if not settings.seed_demo_data:
        return 0

    path = Path(settings.demo_clients_file)
    if not path.exists():
        return 0

    period = previous_month()
    existing = db.query_one(
        "SELECT COUNT(*) AS n FROM client_metrics WHERE period = ?", (period,)
    )
    if existing["n"]:
        return 0

    reporting = get_agency_config().get("reporting", {})
    units = {
        spec["key"]: spec.get("unit")
        for spec in (reporting.get("required_metrics") or [])
        + (reporting.get("optional_metrics") or [])
    }

    clients = (yaml.safe_load(path.read_text()) or {}).get("clients", [])
    rows = []
    for client in clients:
        for key, metric in (client.get("metrics") or {}).items():
            rows.append(
                (
                    ulid(),
                    client["id"],
                    client["name"],
                    period,
                    key,
                    float(metric["value"]),
                    units.get(key),
                    metric.get("source", "manual"),
                    metric.get("validated_by"),
                    now_iso() if metric.get("validated_by") else None,
                    now_iso(),
                )
            )

    if not rows:
        return 0

    with db.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO client_metrics
                (id, client_id, client_name, period, metric_key, value, unit,
                 source, validated_by, validated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (client_id, period, metric_key) DO NOTHING
            """,
            rows,
        )

    log.info("seeded %d demo metric(s) for %s", len(rows), period)
    return len(rows)
