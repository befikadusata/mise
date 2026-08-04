"""Test fixtures.

Every test gets its own database file. Settings are cached, so the environment
has to be set before anything imports the app modules — hence the mutation at
module scope rather than in a fixture.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_TMP = tempfile.mkdtemp(prefix="mise-tests-")

os.environ.setdefault("DATABASE_PATH", str(Path(_TMP) / "test.db"))
os.environ.setdefault("WORKFLOWS_DIR", str(ROOT / "workflows"))
os.environ.setdefault("CONFIG_FILE", str(ROOT / "config" / "rmg.yaml"))
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("MOCK_MODE", "true")


@pytest.fixture(autouse=True)
def clean_db():
    from app import db

    conn = db.connect()
    for table in (
        "step_attempts", "steps", "dead_letters", "documents",
        "remote_refs", "reports", "client_metrics", "rate_budget", "runs",
    ):
        conn.execute(f"DELETE FROM {table}")
    yield


@pytest.fixture
def payload() -> dict:
    return {
        "client_name": "Tony's Pizza & Grill",
        "location": "Austin, TX",
        "services": ["social_media_management", "food_photography"],
        "primary_contact_email": "tony@tonyspizza.example",
    }


@pytest.fixture
def hire() -> dict:
    return {
        "employee_name": "Rosa Marin",
        "role": "Video Producer",
        "department": "video_and_reels",
        "employment_type": "full_time",
        "start_date": "2026-09-01",
        "manager_email": "video@restaurantmediagroup.example",
        "personal_email": "rosa.marin@example.com",
    }
