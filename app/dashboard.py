"""The dashboard: server-rendered HTML over the same read models as the API.

Three deliberate choices, all in the same direction — the dashboard is the thing
you reach for when something is broken, so it must not have failure modes of its
own:

1. **No framework, no build step.** Jinja templates and one 40-line script. The
   repository you clone is the thing that runs; there is no `npm install`
   standing between a reviewer and a working page.
2. **The buttons are real form posts.** Retry and replay work with JavaScript
   disabled, because a control that only exists in JS is a control that is
   missing exactly when the page is being loaded over a bad connection at 11pm.
3. **Polling re-renders on the server.** The live view fetches this same page and
   swaps one region, so there is a single rendering path. A JSON-driven client
   renderer would be a second implementation of every status rule, free to drift.

The per-attempt inspector shows `step_attempts` rows verbatim. It does no
redaction of its own and must not need to: payloads are redacted on write by
`app/redaction.py`, so there is no path by which a secret reaches this page
without already being in the database (docs/05-reliability.md).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import db, reads, replay, review, runs, seed, workflows
from .config import get_settings

router = APIRouter(include_in_schema=False)

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
# Conditionals in a template shouldn't leave craters in the HTML they emit —
# view-source is part of the deliverable when the pitch is "no build step".
templates.env.trim_blocks = True
templates.env.lstrip_blocks = True


# ------------------------------------------------------------------ filters


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def ago(value: str | None) -> str:
    """Relative time, because "4 minutes ago" answers the question and an
    ISO-8601 string makes you do arithmetic to get there."""
    moment = _parse(value)
    if not moment:
        return "—"
    seconds = (datetime.now(timezone.utc) - moment).total_seconds()
    if seconds < 0:
        return f"in {duration(-seconds)}"
    if seconds < 10:
        return "just now"
    return f"{duration(seconds)} ago"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 1:
        # Timestamps are second-resolution, so "0ms" would be a rounding
        # artefact reported as a measurement. Per-call latency is measured
        # properly and shown on the attempt rows.
        return "<1s"
    if seconds < 90:
        return f"{seconds:.1f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def elapsed(start: str | None, end: str | None) -> str:
    """How long something took. Falls back to "still going" against now."""
    first, last = _parse(start), _parse(end)
    if not first:
        return "—"
    return duration(((last or datetime.now(timezone.utc)) - first).total_seconds())


def pretty(value) -> str:
    if value is None:
        return ""
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False)


def humanise(value: str | None) -> str:
    return (value or "").replace("_", " ")


templates.env.filters.update(
    ago=ago, duration=duration, elapsed=elapsed, pretty=pretty, humanise=humanise
)
# `elapsed` takes two arguments and reads better called than piped.
templates.env.globals.update(elapsed=elapsed)


# -------------------------------------------------------------- view models


def _labels(workflow_name: str) -> dict[str, str]:
    """Plain-language step names from the workflow definition.

    Runs pin `workflow_version`, so a run created before a step was renamed may
    reference a step the current file no longer declares. That is a display
    concern only — an absent label falls back to the step key rather than
    failing the page.
    """
    try:
        workflow = workflows.get(workflow_name)
    except workflows.WorkflowError:
        return {}
    return {step.id: step.label for step in workflow.steps if step.label}


def _is_live(detail: dict) -> bool:
    """Whether anything can still change without a human doing something.

    A settled run stops polling. An ops page that reloads a finished run every
    three seconds forever is how a free-tier instance spends its budget.
    """
    return any(step["status"] in ("pending", "running") for step in detail["steps"])


def _progress(run: dict) -> dict:
    """N of M, with skipped steps out of the denominator (see reads.run_list)."""
    return {
        "done": run["steps_succeeded"] or 0,
        "total": (run["steps_total"] or 0) - (run["steps_skipped"] or 0),
    }


def _context(request: Request, **extra) -> dict:
    return {
        "mock_mode": get_settings().mock_mode,
        "flash": request.query_params.get("flash"),
        **extra,
    }


# ------------------------------------------------------------------- pages


@router.get("/")
def index(request: Request, status: str | None = None):
    runs = reads.run_list(limit=50, status=status)
    for run in runs:
        run["progress"] = _progress(run)

    return templates.TemplateResponse(
        request,
        "index.html",
        _context(
            request,
            runs=runs,
            metrics=reads.metrics(),
            dead_letters=reads.dead_letters(),
            status_filter=status,
            live=any(r["steps_open"] for r in runs),
        ),
    )


@router.get("/runs/{run_id}")
def run_page(request: Request, run_id: str):
    detail = reads.run_detail(run_id)
    if not detail:
        raise HTTPException(404, "run not found")

    return templates.TemplateResponse(
        request,
        "run.html",
        _context(
            request,
            run=detail["run"],
            steps=detail["steps"],
            documents=detail["documents"],
            labels=_labels(detail["run"]["workflow"]),
            live=_is_live(detail),
        ),
    )


@router.get("/onboarding/{run_id}")
def tracker_page(request: Request, run_id: str):
    """The client-facing view of one onboarding.

    Keyed by run rather than by client name: a client can legitimately be
    onboarded twice (a second location, a re-signed contract), and a URL that
    silently shows the wrong one is worse than a long URL.
    """
    detail = reads.run_detail(run_id)
    if not detail:
        raise HTTPException(404, "onboarding not found")

    labels = _labels(detail["run"]["workflow"])
    visible = [s for s in detail["steps"] if s["status"] != "skipped"]
    documents = detail["documents"]

    return templates.TemplateResponse(
        request,
        "tracker.html",
        _context(
            request,
            run=detail["run"],
            steps=visible,
            labels=labels,
            documents=documents,
            done=sum(1 for s in visible if s["status"] == "succeeded"),
            total=len(visible),
            outstanding=[d for d in documents if d["status"] == "pending" and d["required"]],
            live=_is_live(detail),
            client_facing=True,
        ),
    )


# ----------------------------------------------------------------- reports


@router.get("/reports")
def reports_page(request: Request):
    """Every report, and every client who could have one.

    Both halves matter: a client with metrics and no report is the actionable
    row, and a client whose metrics are not all validated is the row that
    explains why the button will refuse.
    """
    return templates.TemplateResponse(
        request,
        "reports.html",
        _context(
            request,
            reports=reads.report_list(),
            clients=reads.reportable_clients(),
            driver=get_settings().llm_driver,
            model=get_settings().llm_model,
        ),
    )


@router.get("/reports/{report_id}")
def report_page(request: Request, report_id: str):
    """The review screen: the draft, and the exact numbers it was given.

    Side by side deliberately. Asking someone to approve client-facing copy
    without showing them the inputs is asking them to approve the model's
    honesty, which is not a thing a person can assess by reading fluent prose.
    """
    report = reads.report_detail(report_id)
    if not report:
        raise HTTPException(404, "report not found")

    return templates.TemplateResponse(
        request,
        "report.html",
        _context(request, report=report, live=report["status"] == "draft"),
    )


# ----------------------------------------------------------------- actions
# Form posts, not fetch calls: these have to work on a page whose JavaScript
# never loaded. Each redirects with a message rather than rendering a result,
# so a refresh after acting does not re-submit the action.


async def _form(request: Request) -> dict[str, str]:
    """Parse an `application/x-www-form-urlencoded` body.

    Starlette's `request.form()` asserts on `python-multipart` even for
    urlencoded bodies, and one textarea is not worth a dependency — this is what
    that dependency would do for this form.
    """
    body = (await request.body()).decode("utf-8", "replace")
    return {key: values[0] for key, values in parse_qs(body, keep_blank_values=True).items()}


def _back(run_id: str, message: str) -> RedirectResponse:
    return RedirectResponse(f"/runs/{run_id}?flash={message}", status_code=303)


# `mode` rides in the query string rather than the form body so the app needs no
# multipart parser — one fewer dependency for a two-value choice.
@router.post("/runs/{run_id}/replay")
def replay_action(run_id: str, mode: str = "failed"):
    try:
        result = replay.replay_run(run_id, mode)
    except replay.ReplayError as exc:
        # A refusal is information, not an error page. "This run has nothing
        # failed to replay" is the answer to what the operator was asking.
        return _back(run_id, f"Replay refused — {exc}")
    steps = result["steps_reset"]
    return _back(run_id, f"Re-queued {len(steps)} step(s) in {mode} mode: {', '.join(steps)}")


@router.post("/steps/{step_id}/retry")
def retry_action(step_id: str):
    run_id = db.query_one("SELECT run_id FROM steps WHERE id = ?", (step_id,))
    if not run_id:
        raise HTTPException(404, "step not found")
    try:
        result = replay.retry_step(step_id)
    except replay.ReplayError as exc:
        return _back(run_id["run_id"], f"Retry refused — {exc}")
    return _back(result["run_id"], f"Re-queued {result['step_key']}")


@router.post("/reports/generate")
async def generate_action(request: Request):
    form = await _form(request)
    client_id = form.get("client_id", "")
    period = form.get("period", "") or seed.previous_month()
    if not client_id:
        return RedirectResponse("/reports?flash=No+client+selected", status_code=303)

    run_id, duplicate = runs.request_report(
        client_id, form.get("client_name") or client_id, period
    )
    note = "Report already requested — showing that run" if duplicate else "Generating"
    return RedirectResponse(f"/runs/{run_id}?flash={note}", status_code=303)


@router.post("/reports/{report_id}/review")
async def review_action(report_id: str, request: Request):
    form = await _form(request)
    try:
        result = review.act(
            report_id,
            form.get("action", review.SAVE),
            text=form.get("text"),
            reviewer=form.get("reviewer", ""),
        )
    except review.ReviewError as exc:
        return RedirectResponse(f"/reports/{report_id}?flash={exc}", status_code=303)

    edited = " with your edits" if result["edited"] else ""
    return RedirectResponse(
        f"/reports/{report_id}?flash=Report {result['status']}{edited}", status_code=303
    )
