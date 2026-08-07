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

# Where the mock vendor server is mounted when it rides inside this process
# instead of running as its own container. See `mock_embedded` below.
MOCK_MOUNT = "/mock-api"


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

    # --- form intake bridge -----------------------------------------------
    # Typeform signs with its own scheme and its own secret, so it gets its own
    # variable rather than sharing WEBHOOK_SECRET: the two are rotated by
    # different people on different days, and a shared secret makes rotating
    # either one an outage for both (app/forms.py).
    typeform_secret: str = ""
    form_mappings_file: str = str(ROOT / "config" / "form_mappings.yaml")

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

    # A free Render web service is *one* container, so the hosted demo mounts
    # the mock vendor server inside this process at MOCK_MOUNT and points the
    # adapters at loopback. The adapters do not learn about this: it is the same
    # base-URL substitution MOCK_MODE already is (ADR-0008). Locally the two
    # stay separate containers, which is the more honest shape and costs
    # nothing to keep.
    mock_embedded: bool = False
    # Render supplies PORT; loopback has to agree with whatever it says.
    port: int = 8080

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

    # --- scheduled steps --------------------------------------------------
    # How long a workflow's `after_days:` day lasts. Real time by default; the
    # document-chase demo sets it to 1 so D+2/D+5/D+9 lands in nine seconds
    # instead of nine days. Scaling the clock rather than shortening the
    # schedule keeps the demo running the production numbers
    # (docs/adr/0009-documents-and-scheduled-steps.md).
    schedule_day_seconds: float = 86_400.0

    # --- rate budget ------------------------------------------------------
    # Monday's published limits, read from developer.monday.com/api-reference/
    # docs/rate-limits on 2026-08-07. Both dimensions matter and both are
    # enforced before the call, not just after the 429 (app/budget.py).
    #
    # These are the *free/trial* figures, which are the floor: 1,000 calls a day
    # (Free/Standard/Basic; Pro is 10,000 and Enterprise 25,000) and 1M
    # complexity points a minute (a personal token on a paid account gets 10M).
    # Starting at the floor means the first surprise is a run finishing a minute
    # late rather than a client half-onboarded — and it is one env var to raise
    # once RMG's actual plan is known (open question 1, docs/01).
    monday_daily_call_limit: int = 1000
    monday_complexity_per_minute: int = 1_000_000
    # Stop attempting when less than this fraction of the daily budget is left.
    # A run that completes 20 minutes late beats one that burns the last of the
    # day's quota and blocks every other client's automation.
    rate_budget_reserve_ratio: float = 0.1
    rate_budget_defer_seconds: float = 60.0

    # --- llm --------------------------------------------------------------
    # Three drivers, one request shape between two of them:
    #
    #   mock                the bundled mock model — $0, offline, no download
    #   ollama              a real local model (`docker compose --profile llm up`)
    #   openai_compatible   Groq's free tier, or any OpenAI-shaped endpoint
    #
    # `mock` and `openai_compatible` speak the *same* protocol at different base
    # URLs, exactly like the provisioning adapters: the demo exercises the same
    # parsing and error handling the hosted deployment runs (ADR-0002).
    llm_driver: str = "mock"
    llm_base_url: str = "http://ollama:11434"
    llm_api_key: str = ""
    llm_model: str = "qwen3:4b"
    llm_max_tokens: int = 700
    # Low, not zero. A recap is constrained generation from supplied numbers;
    # sampling variety buys nothing and costs reproducibility.
    llm_temperature: float = 0.2
    # Groq's free tier is 6,000 tokens/minute. Reports queue rather than fan
    # out — a report that generates a minute late is invisible, a 429 halfway
    # through a batch is not.
    llm_tokens_per_minute: int = 6000

    # When the hosted provider cannot serve, draft offline rather than show a
    # reviewer nothing — labelled as such, alerted on, and still validated
    # (app/drafting.py). Falling back only happens once the vendor has either
    # exhausted the step's attempts or told us to come back later than this,
    # because a four-second wait for the real model beats a template.
    llm_fallback_enabled: bool = True
    llm_fallback_after_seconds: float = 30.0

    # --- document verification assist -------------------------------------
    # An advisory triage hint on each uploaded document, written to
    # `documents.verification_json` and shown to the reviewer. It never verifies
    # anything and it never blocks an upload (app/verification.py), so turning
    # it off costs a hint and nothing else — which is the right shape for a
    # feature that depends on a third party being up.
    document_check_enabled: bool = True
    document_check_prompt: str = "document_check.v1"
    # Small on purpose: the answer is a six-key JSON object. A budget large
    # enough for an essay is an invitation to write one.
    document_check_max_tokens: int = 300

    # --- demo data --------------------------------------------------------
    # Seeded at boot when `client_metrics` is empty, so a clean clone and the
    # hosted demo (no persistent disk) both have something to report on.
    seed_demo_data: bool = True
    demo_clients_file: str = str(ROOT / "config" / "demo_clients.yaml")
    prompts_dir: str = str(ROOT / "prompts")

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
    # Render sets this itself, and it is authoritative when present — the
    # alternative is pasting the deployment's own hostname into its own config
    # and finding out it was wrong from a dead link inside an alert.
    render_external_url: str = ""

    # --- resolved endpoints ----------------------------------------------
    @property
    def base_url(self) -> str:
        """Where this deployment answers, from the outside."""
        return (self.render_external_url or self.public_base_url).rstrip("/")

    @property
    def mock_root(self) -> str:
        """Where the mock vendor APIs answer — a sibling container, or ourselves.

        Calling our own process over loopback rather than short-circuiting to
        the ASGI app in memory is deliberate: the request is still serialised,
        sent, parsed, and classified by exactly the code the live path uses. An
        in-memory shortcut would make the hosted demo prove less than the local
        one, which is backwards.
        """
        if self.mock_embedded:
            return f"http://127.0.0.1:{self.port}{MOCK_MOUNT}"
        return self.mock_base_url

    def endpoint(self, adapter: str) -> str:
        """Base URL for an adapter, honouring MOCK_MODE.

        The mock server mounts each vendor under its own prefix so the adapter's
        request paths are byte-identical in both modes.
        """
        if adapter == "llm":
            # The LLM has its own switch. Someone running the provisioning
            # mocks may still want a real local model, and tying the two
            # together would make that a code change.
            if self.llm_driver == "mock":
                return f"{self.mock_root}/llm/v1"
            return self.llm_base_url
        if self.mock_mode:
            return f"{self.mock_root}/{adapter}"
        return {
            "monday": self.monday_base_url,
            "slack": self.slack_base_url,
            "drive": self.drive_base_url,
        }[adapter]

    def token(self, adapter: str) -> str:
        if adapter == "llm":
            return self.llm_api_key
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


@functools.lru_cache
def get_form_mappings() -> dict:
    """Form question → workflow input, keyed by workflow name.

    Same argument as `get_agency_config`, applied to the intake edge: which
    question on which form feeds `services` is a thing that changes whenever
    marketing rewords the form, and it should never be a deploy (app/forms.py).
    """
    path = Path(get_settings().form_mappings_file)
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}
