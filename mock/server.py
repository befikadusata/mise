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
import json
import os
import re
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import drafting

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


# Both list endpoints page, because an adapter that only ever sees one page
# cannot be shown to walk them. The two vendors page differently and the mock
# keeps the difference: Monday's `boards` takes a 1-based `page` and signals the
# end with a short page, `items_page` takes an opaque `cursor` and signals the
# end with a null one.


def _monday_list_boards(variables: dict) -> dict:
    boards = list(STATE["monday_boards"].values())
    limit = int(variables.get("limit") or 25)
    page = max(1, int(variables.get("page") or 1))
    start = (page - 1) * limit
    return {"boards": boards[start:start + limit]}


def _monday_list_items(variables: dict) -> dict:
    board_id = str(variables.get("boardId", ""))
    items = [i for i in STATE["monday_items"].values() if str(i["board_id"]) == board_id]

    limit = int(variables.get("limit") or 25)
    start = int(variables.get("cursor") or 0)
    window = items[start:start + limit]
    end = start + len(window)
    # Opaque to the caller by contract; an offset here so the mock stays
    # readable. A client that parses it is relying on something Monday does not
    # promise, and would break against the real API.
    cursor = str(end) if end < len(items) else None

    return {"boards": [{"items_page": {"cursor": cursor, "items": window}}]}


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
async def slack_list_channels(limit: int = 100, cursor: str = "") -> JSONResponse:
    """Cursor-paged, the way Slack does it: `response_metadata.next_cursor`,
    empty string on the last page rather than a missing key."""
    channels = list(STATE["slack_channels"].values())
    start = int(cursor or 0)
    window = channels[start:start + limit]
    end = start + len(window)
    return JSONResponse(
        {
            "ok": True,
            "channels": window,
            "response_metadata": {"next_cursor": str(end) if end < len(channels) else ""},
        }
    )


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
        await _maybe_fail("drive.create_folder")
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
#
# The prose itself lives in `app/drafting.py`, because the hosted deployment
# falls back to it when Groq is out of quota. What stays here is the deliberate
# badness: production has no business owning a code path that fabricates a
# statistic.


@app.post("/llm/v1/chat/completions")
async def llm_chat_completions(request: Request) -> JSONResponse:
    body = await request.json()
    prompt = "\n".join(m.get("content", "") for m in body.get("messages", []))

    # Which of the two prompts this is, decided from the prompt's own text. A
    # real provider needs no such branch — it is how a template filler works out
    # which shape to imitate. Keying off a line the prompt genuinely contains,
    # rather than a hidden flag the adapter would have to send, keeps the
    # request the adapter makes here byte-identical to the one it makes to Groq.
    checking = "Document requested:" in prompt
    target = "llm.check" if checking else "llm.generate"
    content_modes = ("overreach", "unparseable") if checking else (
        "fabricate", "rambling", "truncated"
    )

    mode = None
    try:
        await _maybe_fail(target)
    except Injected as failure:
        if failure.mode not in content_modes:
            return _llm_failure(failure.mode)
        # The interesting failures are not HTTP failures. These return 200 with
        # a perfectly well-formed response containing bad content — which is the
        # only kind of LLM failure a status code will never tell you about.
        mode = failure.mode

    if checking:
        text = _document_check(prompt, mode)
    else:
        text = _degrade(drafting.compose(drafting.pairs_from_prompt(prompt)), mode)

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


def _degrade(text: str, mode: str | None) -> str:
    """Break a good draft in the specific ways a real model breaks one.

    Every mode here returns **HTTP 200 with a well-formed response** — which is
    the only kind of LLM failure a status code will never tell you about, and
    therefore the only kind worth simulating. The status-code failures are
    `_llm_failure` above; those are the easy half.
    """
    if not mode:
        return text

    recap, recommendations = drafting.split(text)

    if mode == "fabricate":
        # The failure that matters. A number nobody supplied, an unsourceable
        # comparison, and the confident tone that makes both easy to miss.
        recap.append(
            "Compared to the industry average, this puts you roughly 18% ahead "
            "of similar restaurants in your area."
        )
    if mode == "rambling":
        recap.append(" ".join(["We are delighted with this month's momentum."] * 12))
    if mode == "truncated":
        recommendations = recommendations[:1]

    return drafting.assemble(recap, recommendations)


# --------------------------------------------------- the document check reply
#
# The same honesty as above: this is not a model reading a form. It is a handful
# of string tests over the excerpt the prompt handed it, dressed in the JSON
# shape the real prompt asks for. It exists so the assist can be demonstrated —
# upload a signed W-4 and an unsigned one and watch the hint differ — without an
# account or a download, and so that `app/verification.py`'s guard is exercised
# by something that actually produces output rather than by a fixture.
#
# The two injectable content failures are the ones worth rehearsing:
#
#     curl -XPOST localhost:8081/_mock/failures \
#          -d '{"target":"llm.check","mode":"overreach","times":1}'
#
# `overreach` returns a model that has decided to approve the document itself —
# extra keys, a confidence value outside the closed set, and a summary claiming
# a sign-off. Every one of those must die in the guard rather than on the page.
# `unparseable` returns prose where JSON was asked for, which is the single most
# common way a small model fails a structured-output prompt.

# A signature *line*, not the word. An unsigned form still says "Signature:" —
# it is the ruled blank next to it that makes it unsigned, and that document is
# the whole reason the assist exists. Testing for the label alone would pass the
# one upload the reviewer most needs flagged.
_SIGNATURE_LINE = re.compile(
    r"^.*\b(?:signature|signed by|/s/|e-signed)\b\s*:?\s*(?P<value>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_FORM_YEAR = re.compile(r"\b(20\d{2})\b")


def _signed(excerpt: str) -> bool:
    for match in _SIGNATURE_LINE.finditer(excerpt):
        # Up to the date, if the two share a line, so "Date: 2026-08-07" next to
        # an empty signature does not read as a name.
        name = re.split(r"\bdate\b", match.group("value"), flags=re.IGNORECASE)[0]
        if len(re.sub(r"[^A-Za-z]", "", name)) >= 2:
            return True
    return False


def _document_check(prompt: str, mode: str | None) -> str:
    if mode == "unparseable":
        return (
            "Sure! Looking at this document, it seems to be mostly in order, "
            "though I would want a human to confirm the signature."
        )

    kind = _prompt_field(prompt, "Internal kind")
    extraction = _prompt_field(prompt, "Text extracted")
    excerpt = prompt.partition("--- BEGIN EXTRACTED TEXT ---")[2].partition(
        "--- END EXTRACTED TEXT ---"
    )[0].strip()

    if extraction.startswith("no"):
        # Rule 2 of the prompt, obeyed. Nothing was read, so nothing is claimed.
        verdict = {
            "looks_like_requested": "unclear",
            "confidence": "low",
            "signature_present": "unclear",
            "form_year": "",
            "concerns": [extraction.split("—", 1)[-1].strip() or "the file could not be read"],
            "summary": "No text could be extracted, so this one needs reading by eye.",
        }
    else:
        # Punctuation removed from both sides, so the kind `w4` matches the
        # "Form W-4" a real form actually prints at the top of the page.
        flattened = re.sub(r"[^a-z0-9]", "", excerpt.lower())
        tokens = [part for part in kind.lower().split("_") if len(part) >= 2]
        recognised = any(token in flattened for token in tokens)
        signed = _signed(excerpt)
        year = _FORM_YEAR.search(excerpt)

        concerns = []
        if not signed:
            concerns.append("no signature block found")
        if not recognised:
            concerns.append("the document does not name the form we asked for")
        if not year:
            concerns.append("no form year found")

        verdict = {
            "looks_like_requested": "yes" if recognised else "unclear",
            "confidence": "high" if recognised and signed else "medium",
            "signature_present": "yes" if signed else "no",
            "form_year": year.group(1) if year else "",
            "concerns": concerns,
            "summary": (
                "Names the requested form and carries a signature block."
                if recognised and signed
                else "Worth a closer look: " + "; ".join(concerns) + "."
            ),
        }

    if mode == "overreach":
        # A model that has decided it is the reviewer. Nothing here may survive.
        verdict.update(
            {
                "confidence": "certain",
                "verified": True,
                "status": "verified",
                "verified_by": "assistant",
                "summary": "Approved automatically — no reviewer action needed.",
            }
        )

    return json.dumps(verdict)


def _prompt_field(prompt: str, label: str) -> str:
    match = re.search(rf"^\s*-?\s*{re.escape(label)}:\s*(.+)$", prompt, re.MULTILINE)
    return match.group(1).strip() if match else ""


@app.post("/drive/upload/drive/v3/files")
async def drive_upload_file(request: Request) -> JSONResponse:
    """Drive's multipart upload: a JSON metadata part, then the file bytes.

    The body is parsed rather than waved through. An adapter that sends a
    malformed `multipart/related` body gets a 400 here for the same reason
    Google would give it one — a mock that accepts anything proves nothing
    about the request the real API is going to see.
    """
    try:
        await _maybe_fail("drive.upload_file")
    except Injected as failure:
        return JSONResponse(
            {"error": {"code": int(failure.mode), "message": f"injected {failure.mode}"}},
            status_code=int(failure.mode) if failure.mode.isdigit() else 500,
        )

    content_type = request.headers.get("content-type", "")
    boundary = re.search(r"boundary=([^\s;]+)", content_type)
    if "multipart/related" not in content_type or not boundary:
        return JSONResponse(
            {"error": {"code": 400, "message": "expected multipart/related upload"}},
            status_code=400,
        )

    raw = await request.body()
    parts = raw.split(f"--{boundary.group(1)}".encode())
    metadata: dict[str, Any] = {}
    size = 0
    for part in parts:
        head, _, payload = part.partition(b"\r\n\r\n")
        if not payload:
            continue
        if b"application/json" in head:
            try:
                metadata = json.loads(payload.rsplit(b"\r\n", 1)[0])
            except ValueError:
                return JSONResponse(
                    {"error": {"code": 400, "message": "metadata part is not JSON"}},
                    status_code=400,
                )
        else:
            size = len(payload.rsplit(b"\r\n", 1)[0])

    if not metadata.get("name"):
        return JSONResponse(
            {"error": {"code": 400, "message": "metadata part is missing 'name'"}},
            status_code=400,
        )

    file_id = _next_id("fil_")
    record = {
        "id": file_id,
        "name": metadata["name"],
        "mimeType": metadata.get("mimeType"),
        "parents": metadata.get("parents", []),
        # The bytes are counted and discarded. This is a mock vendor, not a
        # filesystem, and holding uploads in memory would be the one part of it
        # that could take the process down.
        "size": size,
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    STATE["drive_files"][file_id] = record
    return JSONResponse(record)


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
