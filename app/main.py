"""FastAPI application: intake, read API, and the in-process worker.

One process, one file-backed database. The worker is an asyncio task inside the
same app rather than a second service, because at this volume a broker would be
infrastructure with nothing to do (docs/adr/0003-sqlite-and-polling-worker.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from . import (
    dashboard,
    db,
    forms,
    reads,
    replay,
    review,
    runs,
    seed,
    webhooks,
    worker,
    workflows,
)
from .config import MOCK_MOUNT, get_settings

logging.basicConfig(
    level=get_settings().log_level,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("mise")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db.connect()

    # Load every workflow at boot so a malformed YAML file fails here, loudly,
    # rather than halfway through provisioning a client.
    loaded = workflows.load_all()
    log.info("loaded %d workflow(s): %s", len(loaded), ", ".join(sorted(loaded)))

    # Same reasoning one layer out: a form mapping that cannot produce a
    # workflow's required inputs should fail here rather than reject a client's
    # submission with a 400 that reads like the client's fault (ADR-0010).
    for name, fields in forms.validate_mappings().items():
        log.info("form mapping '%s': %d field(s)", name, fields)
    log.info("mock_mode=%s llm_driver=%s", settings.mock_mode, settings.llm_driver)

    # The hosted demo has no persistent disk, so this is what stands between a
    # reviewer and an empty reports page.
    if seeded := seed.seed_demo_data():
        log.info("seeded %d demo metric(s)", seeded)

    stop = asyncio.Event()
    task: asyncio.Task | None = None
    if settings.worker_enabled:
        task = asyncio.create_task(worker.run_forever(stop))

    try:
        yield
    finally:
        stop.set()
        if task:
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, timeout=5)
        db.close()


app = FastAPI(
    title="Mise",
    description="Onboarding and reporting orchestration.",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(webhooks.router)
app.include_router(forms.router)
app.include_router(dashboard.router)

if get_settings().mock_embedded:
    # A free Render web service is one container, so the mock vendor APIs ride
    # along inside this process rather than becoming a second service that also
    # sleeps after fifteen minutes and has to be woken separately (ADR-0008).
    #
    # The import is inside the branch on purpose: a deployment running against
    # real vendors should not have the mock server in its route table at all.
    from mock.server import app as mock_app

    app.mount(MOCK_MOUNT, mock_app)
    log.info("mock vendor APIs mounted in-process at %s", MOCK_MOUNT)
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
    name="static",
)

api = APIRouter(prefix="/api", tags=["api"])

# The read routes are thin: every query lives in `reads`, which the dashboard
# renders from too. Two surfaces answering "did this step succeed" from two
# queries is two answers waiting to disagree.


@api.get("/runs")
def list_runs(limit: int = 50, status: str | None = None) -> dict:
    return {"runs": reads.run_list(limit=limit, status=status)}


@api.get("/runs/{run_id}")
def get_run(run_id: str) -> dict:
    detail = reads.run_detail(run_id)
    if not detail:
        raise HTTPException(404, "run not found")
    return detail


@api.post("/runs/{run_id}/replay")
def replay_run(run_id: str, mode: str = "failed") -> dict:
    """Re-queue a run's steps.

    `mode=failed` is the operational path: fix whatever broke, replay, and only
    the dead-lettered step and its blocked dependents run again.

    `mode=all` resets even the successful steps. It exists to prove the ledger:
    the whole workflow re-executes and the vendor state must come out
    unchanged, because every create short-circuits on its `remote_refs` entry.
    """
    try:
        return replay.replay_run(run_id, mode)
    except replay.ReplayError as exc:
        raise HTTPException(400, str(exc)) from exc


@api.post("/steps/{step_id}/retry")
def retry_step(step_id: str) -> dict:
    try:
        return replay.retry_step(step_id)
    except replay.ReplayError as exc:
        raise HTTPException(400, str(exc)) from exc


@api.get("/reports")
def list_reports(limit: int = 50) -> dict:
    return {"reports": reads.report_list(limit=limit), "clients": reads.reportable_clients()}


@api.get("/reports/{report_id}")
def get_report(report_id: str) -> dict:
    report = reads.report_detail(report_id)
    if not report:
        raise HTTPException(404, "report not found")
    return report


@api.post("/reports")
def create_report(body: dict) -> dict:
    """Request a monthly report. Idempotent per (client, period).

    The scheduled trigger on the 1st of the month posts exactly this.
    """
    for key in ("client_id", "period"):
        if not body.get(key):
            raise HTTPException(400, f"missing '{key}'")
    # An absent name is resolved from the metrics rather than from the id.
    run_id, duplicate = runs.request_report(
        body["client_id"], body.get("client_name") or "", body["period"]
    )
    return {"run_id": run_id, "status": "duplicate" if duplicate else "accepted"}


@api.post("/reports/{report_id}/review")
def review_report(report_id: str, body: dict) -> dict:
    try:
        return review.act(
            report_id,
            body.get("action", review.SAVE),
            text=body.get("text"),
            reviewer=body.get("reviewer", ""),
        )
    except review.ReviewError as exc:
        raise HTTPException(400, str(exc)) from exc


@api.get("/dead-letters")
def list_dead_letters(include_resolved: bool = False) -> dict:
    return {"dead_letters": reads.dead_letters(include_resolved)}


@api.get("/workflows")
def list_workflows() -> dict:
    return {
        name: {
            "version": wf.version,
            "required_inputs": wf.required_inputs,
            "steps": [
                {"id": s.id, "adapter": s.adapter, "action": s.action,
                 "depends_on": s.depends_on, "when": s.when}
                for s in wf.steps
            ],
        }
        for name, wf in workflows.load_all().items()
    }


app.include_router(api)


@app.get("/health")
def health() -> dict:
    settings = get_settings()
    return {
        "status": "ok",
        "mock_mode": settings.mock_mode,
        # Whether the mock vendor APIs answer from this process at MOCK_MOUNT or
        # from a sibling container. The deployment verifier asks, because
        # "/mock-api is not there" is a failure on the hosted shape and simply
        # not applicable on the local one (ADR-0008).
        "mock_embedded": settings.mock_embedded,
        "worker_last_tick_at": worker.last_tick_at(),
    }


@app.get("/metrics")
def metrics() -> dict:
    """Operational counters — the same numbers the dashboard renders as tiles."""
    return reads.metrics()
