"""Configuration. Everything is an environment variable.

The mock/real switch is deliberately *not* a code path — it is the base URL each
adapter points at. See docs/adr/0002-adapter-seam.md.
"""

from __future__ import annotations

import functools
from pathlib import Path

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- core ------------------------------------------------------------
    database_path: str = str(ROOT / "data" / "mise.db")
    workflows_dir: str = str(ROOT / "workflows")
    config_file: str = str(ROOT / "config" / "rmg.yaml")
    log_level: str = "INFO"

    # --- webhook security -------------------------------------------------
    webhook_secret: str = "dev-secret-change-me"
    webhook_max_skew_seconds: int = 300
    # Off only for the bundled demo scripts; the hosted demo keeps it on.
    webhook_require_signature: bool = True

    # --- worker -----------------------------------------------------------
    worker_enabled: bool = True
    worker_poll_interval_ms: int = 500
    worker_batch_size: int = 10
    worker_lease_seconds: int = 120

    # --- adapter endpoints ------------------------------------------------
    # MOCK_MODE=true points the provisioning adapters at the bundled mock
    # server. Setting it false and supplying real tokens is the only change
    # needed to run against live APIs.
    mock_mode: bool = True
    mock_base_url: str = "http://mock:8081"

    monday_base_url: str = "https://api.monday.com/v2"
    monday_token: str = ""

    slack_base_url: str = "https://slack.com/api"
    slack_token: str = ""

    drive_base_url: str = "https://www.googleapis.com"
    drive_token: str = ""

    http_timeout_seconds: float = 15.0

    # --- retry policy -----------------------------------------------------
    # Backoff is min(base * 2^attempt, max) with ±25% jitter. The jitter is not
    # decoration: without it, six parallel Monday steps that all hit the rate
    # limit retry in lockstep and hit it again (docs/05-reliability.md).
    retry_base_seconds: float = 2.0
    retry_max_seconds: float = 300.0
    # A rate limit doesn't consume an attempt, so it needs its own ceiling.
    retry_max_rate_limit_deferrals: int = 20

    # --- rate budget ------------------------------------------------------
    # Monday's published limits for the plans RMG would be on. Both dimensions
    # matter: complexity points per minute *and* calls per day.
    monday_daily_call_limit: int = 1000
    monday_complexity_per_minute: int = 1_000_000
    # Stop attempting when less than this fraction of the daily budget is left.
    # A run that completes 20 minutes late beats one that burns the last of the
    # day's quota and blocks every other client's automation.
    rate_budget_reserve_ratio: float = 0.1
    rate_budget_defer_seconds: float = 60.0

    # --- notifications ----------------------------------------------------
    notify_driver: str = "telegram"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    notify_target: str = ""  # Slack channel when notify_driver=slack
    # Alerts are deduplicated per (run_id, step_id, error_class): an alerting
    # system that floods during an incident is one people mute.
    notify_cooldown_seconds: int = 900
    # Used to build the deep link in an alert back to the failing run.
    public_base_url: str = "http://localhost:8080"

    # --- resolved endpoints ----------------------------------------------
    def endpoint(self, adapter: str) -> str:
        """Base URL for an adapter, honouring MOCK_MODE.

        The mock server mounts each vendor under its own prefix so the adapter's
        request paths are byte-identical in both modes.
        """
        if self.mock_mode:
            return f"{self.mock_base_url}/{adapter}"
        return {
            "monday": self.monday_base_url,
            "slack": self.slack_base_url,
            "drive": self.drive_base_url,
        }[adapter]

    def token(self, adapter: str) -> str:
        if self.mock_mode:
            return "mock-token"
        return {
            "monday": self.monday_token,
            "slack": self.slack_token,
            "drive": self.drive_token,
        }[adapter]


@functools.lru_cache
def get_settings() -> Settings:
    return Settings()


@functools.lru_cache
def get_agency_config() -> dict:
    """Agency-specific values referenced from workflow YAML as `config.*`.

    Kept out of the workflow files so that the same workflow definition works
    for a different Monday template without editing the flow itself — this is
    open question 1 in docs/01-problem-and-scope.md.
    """
    path = Path(get_settings().config_file)
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}
