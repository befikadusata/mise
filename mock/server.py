"""Mock vendor API server.

Speaks the *shapes* of Monday GraphQL, the Slack Web API, and Drive v3 — not
approximations of them. The point (docs/adr/0002-adapter-seam.md) is that the
adapters run their real production code path against this, including the two
vendor quirks that matter most:

* Monday returns **HTTP 200 with an `errors` array**.
* Slack returns **HTTP 200 with `{"ok": false}`** — and `name_taken` for a
  channel that already exists, which the adapter treats as success.

It also injects failures on demand, because a reliability story you cannot
trigger on cue is not demonstrable.

    # from the environment, at boot
    MOCK_FAIL_MONDAY_CREATE_ITEM=500

    # or at runtime, mid-demo
    curl -XPOST localhost:8081/_mock/failures \
         -d '{"target":"monday.create_item","mode":"500","times":2}'
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Mise mock vendor APIs", version="0.1.0")

# Mutable so a demo can slow the vendors down at runtime — which is what makes
# "kill the worker mid-run" a reproducible step rather than a race against a
# one-second run.
LATENCY = {"ms": int(os.getenv("MOCK_LATENCY_MS", "0"))}

# Monday's complexity budget, counted down like the real one so the adapter has
# something truthful to record against `rate_budget`.
COMPLEXITY = {"remaining": 1_000_000, "per_call": 10}

_counter = itertools.count(1000)


def _next_id(prefix: str) -> str:
    return f"{prefix}{next(_counter)}"


# --------------------------------------------------------------------- state

STATE: dict[str, dict[str, Any]] = {
    "monday_boards": {},   # id -> {id, name}
    "monday_items": {},    # id -> {id, name, board_id, group_id, column_values}
    "slack_channels": {},  # id -> {id, name, members}
    "slack_users": {},     # email -> {id, email}
    "drive_files": {},     # id -> {id, name, parents, mimeType}
}

# target -> {"mode": str, "times": int}. times<0 means "until reset".
FAILURES: dict[str, dict] = {}


def _load_env_failures() -> None:
    """MOCK_FAIL_MONDAY_CREATE_ITEM=500 -> {"monday.create_item": {...}}"""
    for key, value in os.environ.items():
        match = re.fullmatch(r"MOCK_FAIL_([A-Z]+)_([A-Z_]+)", key)
        if not match:
            continue
        adapter, action = match.group(1).lower(), match.group(2).lower()
        FAILURES[f"{adapter}.{action}"] = {"mode": value, "times": -1}


_load_env_failures()


class Injected(Exception):
    def __init__(self, mode: str):
        self.mode = mode


async def _maybe_fail(target: str) -> None:
    """Consume one unit of any failure configured for this operation."""
    if LATENCY["ms"]:
        await asyncio.sleep(LATENCY["ms"] / 1000)

    rule = FAILURES.get(target)
    if not rule:
        return
    if rule["times"] == 0:
        return
    if rule["times"] > 0:
        rule["times"] -= 1

    mode = rule["mode"]
    if mode == "timeout":
        await asyncio.sleep(30)  # longer than the adapter's HTTP timeout
    raise Injected(mode)


# ------------------------------------------------------------------- control


@app.post("/_mock/failures")
async def set_failure(request: Request) -> dict:
    body = await request.json()
    target = body["target"]
    FAILURES[target] = {"mode": str(body.get("mode", "500")), "times": int(body.get("times", 1))}
    return {"ok": True, "failures": FAILURES}


@app.get("/_mock/failures")
def get_failures() -> dict:
    return {"failures": FAILURES}


@app.post("/_mock/latency")
async def set_latency(request: Request) -> dict:
    """Slow every vendor down, so a run lasts long enough to interrupt."""
    body = await request.json()
    LATENCY["ms"] = int(body.get("ms", 0))
    return {"ok": True, "latency_ms": LATENCY["ms"]}


@app.post("/_mock/reset")
def reset() -> dict:
    for bucket in STATE.values():
        bucket.clear()
    FAILURES.clear()
    LATENCY["ms"] = int(os.getenv("MOCK_LATENCY_MS", "0"))
    COMPLEXITY["remaining"] = 1_000_000
    _load_env_failures()
    return {"ok": True}


@app.get("/_mock/state")
def get_state() -> dict:
    """Counts are what the idempotency proof asserts against."""
    return {
        "counts": {name: len(bucket) for name, bucket in STATE.items()},
        "state": STATE,
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# -------------------------------------------------------------------- monday


@app.post("/monday")
async def monday(request: Request) -> JSONResponse:
    body = await request.json()
    query = body.get("query", "")
    variables = body.get("variables", {}) or {}

    # Order matters: the items_page query also mentions `boards`, so the more
    # specific match has to be tested first.
    if "create_board" in query:
        operation, handler = "create_board_from_template", _monday_create_board
    elif "create_item" in query:
        operation, handler = "create_item", _monday_create_item
    elif "items_page" in query:
        operation, handler = "items_page", _monday_list_items
    elif "boards" in query:
        operation, handler = "boards", _monday_list_boards
    else:
        return JSONResponse({"errors": [{"message": "unsupported query"}]}, status_code=200)

    try:
        await _maybe_fail(f"monday.{operation}")
    except Injected as failure:
        return _monday_failure(failure.mode)

    data = handler(variables)
    if "complexity" in query:
        before = COMPLEXITY["remaining"]
        COMPLEXITY["remaining"] = max(0, before - COMPLEXITY["per_call"])
        data["complexity"] = {
            "query": COMPLEXITY["per_call"],
            "before": before,
            "after": COMPLEXITY["remaining"],
        }

    return JSONResponse({"data": data}, status_code=200)


def _monday_failure(mode: str) -> JSONResponse:
    if mode in ("429", "rate_limited"):
        # Monday reports this as HTTP 200 with an error body plus the exact
        # number of seconds to wait — the adapter honours that value rather
        # than applying its own backoff curve.
        return JSONResponse(
            {
                "errors": [{"message": "Complexity budget exhausted"}],
                "error_code": "ComplexityException",
                "retry_in_seconds": 5,
            },
            status_code=200,
        )
    if mode == "graphql_error":
        return JSONResponse(
            {"errors": [{"message": "Column 'text99' does not exist on board"}]},
            status_code=200,
        )
    return JSONResponse({"error_message": f"injected {mode}"}, status_code=int(mode))


def _monday_create_board(variables: dict) -> dict:
    board_id = _next_id("brd_")
    STATE["monday_boards"][board_id] = {"id": board_id, "name": variables["name"]}
    return {"create_board": {"id": board_id, "name": variables["name"]}}


def _monday_create_item(variables: dict) -> dict:
    item_id = _next_id("itm_")
    STATE["monday_items"][item_id] = {
        "id": item_id,
        "name": variables["name"],
        "board_id": variables["boardId"],
        "group_id": variables.get("groupId"),
        "column_values": variables.get("columnValues"),
    }
    return {"create_item": {"id": item_id, "name": variables["name"]}}


def _monday_list_boards(variables: dict) -> dict:
    return {"boards": list(STATE["monday_boards"].values())}


def _monday_list_items(variables: dict) -> dict:
    board_id = str(variables.get("boardId", ""))
    items = [i for i in STATE["monday_items"].values() if str(i["board_id"]) == board_id]
    return {"boards": [{"items_page": {"items": items}}]}


# --------------------------------------------------------------------- slack


@app.post("/slack/conversations.create")
async def slack_create_channel(request: Request) -> JSONResponse:
    body = await request.json()
    name = body["name"]

    try:
        await _maybe_fail("slack.create_channel")
    except Injected as failure:
        return _slack_failure(failure.mode)

    for channel in STATE["slack_channels"].values():
        if channel["name"] == name:
            # The one genuinely useful idempotency signal any of these vendors
            # gives us.
            return JSONResponse({"ok": False, "error": "name_taken"}, status_code=200)

    channel_id = _next_id("C")
    STATE["slack_channels"][channel_id] = {"id": channel_id, "name": name, "members": []}
    return JSONResponse({"ok": True, "channel": STATE["slack_channels"][channel_id]})


@app.get("/slack/conversations.list")
async def slack_list_channels() -> JSONResponse:
    return JSONResponse({"ok": True, "channels": list(STATE["slack_channels"].values())})


@app.get("/slack/users.lookupByEmail")
async def slack_lookup_user(email: str) -> JSONResponse:
    user = STATE["slack_users"].setdefault(
        email, {"id": _next_id("U"), "email": email, "name": email.split("@")[0]}
    )
    return JSONResponse({"ok": True, "user": user})


@app.post("/slack/conversations.invite")
async def slack_invite(request: Request) -> JSONResponse:
    body = await request.json()
    channel = STATE["slack_channels"].get(body["channel"])
    if not channel:
        return JSONResponse({"ok": False, "error": "channel_not_found"}, status_code=200)

    added = [u for u in body["users"].split(",") if u not in channel["members"]]
    channel["members"].extend(added)
    if not added:
        return JSONResponse({"ok": False, "error": "already_in_channel"}, status_code=200)
    return JSONResponse({"ok": True, "channel": channel})


@app.post("/slack/chat.postMessage")
async def slack_post_message(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        await _maybe_fail("slack.post_message")
    except Injected as failure:
        return _slack_failure(failure.mode)
    return JSONResponse(
        {"ok": True, "channel": body["channel"], "ts": f"{time.time():.6f}"}
    )


def _slack_failure(mode: str) -> JSONResponse:
    if mode in ("429", "rate_limited"):
        return JSONResponse(
            {"ok": False, "error": "ratelimited"}, status_code=200, headers={"Retry-After": "3"}
        )
    if mode in ("401", "auth"):
        return JSONResponse({"ok": False, "error": "invalid_auth"}, status_code=200)
    if mode == "500":
        return JSONResponse({"ok": False, "error": "internal_error"}, status_code=200)
    return JSONResponse({"ok": False, "error": f"injected_{mode}"}, status_code=200)


# --------------------------------------------------------------------- drive


@app.post("/drive/drive/v3/files")
async def drive_create_file(request: Request) -> JSONResponse:
    body = await request.json()

    try:
        await _maybe_fail("drive.create_client_folder")
    except Injected as failure:
        return JSONResponse(
            {"error": {"code": int(failure.mode), "message": f"injected {failure.mode}"}},
            status_code=int(failure.mode) if failure.mode.isdigit() else 500,
        )

    file_id = _next_id("fld_")
    record = {
        "id": file_id,
        "name": body["name"],
        "mimeType": body.get("mimeType"),
        # Drive happily allows duplicate names in the same parent — it gives us
        # nothing to deduplicate against, which is why the ledger exists.
        "parents": body.get("parents", []),
        "webViewLink": f"https://drive.google.com/drive/folders/{file_id}",
    }
    STATE["drive_files"][file_id] = record
    return JSONResponse(record)


# ----------------------------------------------------------------------- llm


# Be honest about what this is: it is not a language model. It is a template
# filler that speaks the OpenAI chat-completions protocol, reads the metric
# block out of the prompt it was given, and writes those exact numbers back in
# sentences. It exists so `docker compose up` produces a real, end-to-end report
# with no account, no API key, and no 2.5 GB model download — and so the
# guardrail can be demonstrated on demand:
#
#     curl -XPOST localhost:8081/_mock/failures \
#          -d '{"target":"llm.generate","mode":"fabricate","times":1}'
#
# `fabricate` makes it invent a number and cite an industry average, which is
# exactly what a real model does wrong. The validator in app/validation.py has
# to catch it, and the point of that check is that its strength does not depend
# on which model produced the text — including this one.
#
# For an actual model: `docker compose --profile llm up` with LLM_DRIVER=ollama,
# or Groq's free tier with LLM_DRIVER=openai_compatible.

_METRIC_LINE = re.compile(r"^- (?P<label>[^:]+):\s*(?P<display>.+?)\s*$", re.MULTILINE)


@app.post("/llm/v1/chat/completions")
async def llm_chat_completions(request: Request) -> JSONResponse:
    body = await request.json()

    mode = None
    try:
        await _maybe_fail("llm.generate")
    except Injected as failure:
        if failure.mode not in ("fabricate", "rambling", "truncated"):
            return _llm_failure(failure.mode)
        # The interesting failures are not HTTP failures. These return 200 with
        # a perfectly well-formed response containing bad content — which is the
        # only kind of LLM failure a status code will never tell you about.
        mode = failure.mode

    prompt = "\n".join(m.get("content", "") for m in body.get("messages", []))
    text = _compose_recap(_METRIC_LINE.findall(prompt), mode)

    return JSONResponse(
        {
            "id": _next_id("chatcmpl-"),
            "object": "chat.completion",
            "model": body.get("model", "mock-model"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            # Rough but honest: the adapter debits these against the token
            # budget, so a plausible number keeps that machinery exercised.
            "usage": {
                "prompt_tokens": len(prompt) // 4,
                "completion_tokens": len(text) // 4,
                "total_tokens": (len(prompt) + len(text)) // 4,
            },
        }
    )


def _llm_failure(mode: str) -> JSONResponse:
    if mode in ("429", "rate_limited"):
        return JSONResponse(
            {"error": {"message": "Rate limit reached", "type": "rate_limit_exceeded"}},
            status_code=429,
            headers={"Retry-After": "4"},
        )
    if mode == "model_not_found":
        # What Ollama says before you have pulled the model. Terminal: retrying
        # will not download it.
        return JSONResponse({"error": "model 'qwen3:4b' not found"}, status_code=404)
    if mode == "empty":
        return JSONResponse(
            {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""}}]}
        )
    return JSONResponse(
        {"error": {"message": f"injected {mode}"}},
        status_code=int(mode) if mode.isdigit() else 500,
    )


def _compose_recap(metrics: list[tuple[str, str]], mode: str | None) -> str:
    """Write the recap from the supplied numbers, and only those."""
    values = {label.strip(): display.strip() for label, display in metrics}

    def value_of(*labels: str) -> str | None:
        for label in labels:
            if label in values:
                return values[label]
        return None

    views = value_of("Google Business Profile views")
    directions = value_of("Direction requests")
    reach = value_of("Instagram accounts reached")
    followers = value_of("New Instagram followers")
    reviews = value_of("New Google reviews")
    rating = value_of("Average review rating")
    sessions = value_of("Website sessions")
    opens = value_of("Email open rate")
    spend = value_of("Google Ads spend")
    conversions = value_of("Ads-attributed calls and bookings")

    recap = [
        (
            f"Your Google listing was seen {views} times last month, and {directions} "
            "of those people went on to ask for directions to your door. That second "
            "number is the one we care about most, because it is the one that ends "
            "with somebody walking in and sitting down."
        ),
        (
            f"On Instagram we reached {reach} accounts and picked up {followers} new "
            f"followers, which came mostly from the food and kitchen posts. {reviews} "
            f"guests left you a new Google review, and your rating is sitting at "
            f"{rating}. Your website had {sessions} visits over the month, and {opens} "
            "of the people we emailed opened the message — the menu update was the "
            "one they opened most."
        ),
    ]
    if spend and conversions:
        recap.append(
            f"You spent {spend} on Google Ads, and that brought in {conversions} "
            "calls and bookings we can trace directly back to the campaign rather "
            "than guess at."
        )
    else:
        recap.append(
            "All of the above came from the work already in place — no paid "
            "budget went out this month, so none of these numbers were bought."
        )

    if mode == "fabricate":
        # The failure that matters. A number nobody supplied, an unsourceable
        # comparison, and the confident tone that makes both easy to miss.
        recap.append(
            "Compared to the industry average, this puts you roughly 18% ahead "
            "of similar restaurants in your area."
        )
    if mode == "rambling":
        recap.append(" ".join(["We are delighted with this month's momentum."] * 12))

    recommendations = [
        (
            "Post two short kitchen videos a week — they are what pulled the most "
            "reach for you last month."
        ),
        (
            "Reply to every new review within a day; it is the fastest way to keep "
            "your rating where it is."
        ),
        "Add your updated menu photos to the Google listing before the weekend rush.",
    ]
    if mode == "truncated":
        recommendations = recommendations[:1]

    return (
        "## Recap\n\n"
        + "\n\n".join(recap)
        + "\n\n## Recommendations\n\n"
        + "\n".join(f"- {line}" for line in recommendations)
    )


# Drive's `q` grammar escapes a quote inside a literal as \'. Parsing that
# properly here is the point: an adapter that forgets to escape must fail
# against the mock the same way it would fail against Google.
_Q_LITERAL = r"'((?:[^'\\]|\\.)*)'"


def _unquote(value: str) -> str:
    return value.replace("\\'", "'").replace("\\\\", "\\")


@app.get("/drive/drive/v3/files")
async def drive_list_files(q: str = "") -> JSONResponse:
    """Supports the `name = '…' and mimeType = '…' and '…' in parents` form."""
    name_match = re.search(rf"name\s*=\s*{_Q_LITERAL}", q)
    mime_match = re.search(rf"mimeType\s*=\s*{_Q_LITERAL}", q)
    parent_match = re.search(rf"{_Q_LITERAL}\s+in\s+parents", q)

    files = list(STATE["drive_files"].values())
    if name_match:
        files = [f for f in files if f["name"] == _unquote(name_match.group(1))]
    if mime_match:
        files = [f for f in files if f.get("mimeType") == _unquote(mime_match.group(1))]
    if parent_match:
        parent = _unquote(parent_match.group(1))
        files = [f for f in files if parent in (f.get("parents") or [])]

    return JSONResponse({"files": files})
