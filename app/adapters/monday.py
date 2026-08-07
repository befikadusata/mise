"""Monday.com adapter (GraphQL).

Four Monday-specific facts shape this file (docs/04-integrations.md):

1. GraphQL returns **HTTP 200 with an `errors` array** on failure. Status-code
   checking alone would record every failure as a success.
2. `column_values` is a **JSON-encoded string**, not a JSON object. Sending an
   object is a 200-with-errors response, which is why (1) matters so much.
3. Rate limiting is **two-dimensional** — complexity points per minute *and*
   calls per day — and the complexity budget is returned on every write, so we
   read it rather than guessing.
4. There is **no idempotency key**. Monday documents no dedupe mechanism for
   `create_item`, so every create here is preceded by a search for the object it
   is about to create (docs/05-reliability.md#closing-the-last-gap).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .. import budget
from ..config import get_agency_config
from .base import AdapterError, ErrorClass, Result, VendorClient

log = logging.getLogger("mise.adapters.monday")

# Monday reports rate limiting inside the errors array rather than as a 429.
_RATE_LIMIT_CODES = {"ComplexityException", "RateLimitExceeded", "DAILY_LIMIT_EXCEEDED"}


def _classify_body(status: int, body) -> None:
    if not isinstance(body, dict):
        return
    errors = body.get("errors") or body.get("error_message")
    if not errors:
        return

    text = json.dumps(errors)[:400]
    code = body.get("error_code") or ""

    if code in _RATE_LIMIT_CODES or "Complexity" in text or "rate limit" in text.lower():
        raise AdapterError(
            ErrorClass.RATE_LIMITED,
            f"monday rate limit: {text}",
            retry_after=_retry_seconds(body),
            status=status,
        )
    # A GraphQL validation error will never become valid by being sent again.
    raise AdapterError(ErrorClass.TERMINAL, f"monday error: {text}", status=status)


def _retry_seconds(body: dict) -> float | None:
    """Monday tells us when its window resets; use that, not our own curve."""
    for key in ("retry_in_seconds", "retryInSeconds"):
        if key in body:
            try:
                return float(body[key])
            except (TypeError, ValueError):
                pass
    return None


def _client() -> VendorClient:
    return VendorClient(adapter="monday", body_classifier=_classify_body)


async def _graphql(client: VendorClient, query: str, variables: dict) -> dict:
    body = await client.request("POST", "", json={"query": query, "variables": variables})
    data = (body or {}).get("data")
    if data is None:
        raise AdapterError(ErrorClass.TERMINAL, f"monday returned no data: {str(body)[:300]}")

    # Monday returns the remaining complexity budget on every operation that
    # asks for it. Recording what it actually costs beats modelling it.
    if isinstance(data.get("complexity"), dict):
        with_cost = data["complexity"].get("query")
        if isinstance(with_cost, int):
            budget.record("monday", calls=0, complexity=with_cost)

    return data


# The `complexity` block rides along on every mutation: it is one field, it is
# free, and it turns the daily budget from a guess into a measurement.
_COMPLEXITY = "complexity { query before after }"

_CREATE_BOARD = f"""
mutation ($name: String!, $templateId: ID) {{
  {_COMPLEXITY}
  create_board (board_name: $name, board_kind: public, template_id: $templateId) {{
    id
    name
  }}
}}
"""

_CREATE_ITEM = f"""
mutation ($boardId: ID!, $groupId: String!, $name: String!, $columnValues: JSON!) {{
  {_COMPLEXITY}
  create_item (
    board_id: $boardId
    group_id: $groupId
    item_name: $name
    column_values: $columnValues
  ) {{
    id
    name
  }}
}}
"""

_FIND_BOARD = """
query ($limit: Int!, $page: Int!) {
  boards (limit: $limit, page: $page) { id name }
}
"""

_FIND_ITEM = """
query ($boardId: ID!, $limit: Int!, $cursor: String) {
  boards (ids: [$boardId]) {
    items_page (limit: $limit, cursor: $cursor) {
      cursor
      items { id name }
    }
  }
}
"""

# Monday offers no name filter on either query, so the natural-key search is a
# client-side scan and the scan has to cover everything. One unpaginated page
# was the original shape of this code and it was wrong in the one way that
# matters: past the page size the search silently misses and the create it was
# guarding runs anyway, producing the duplicate client board this whole project
# exists to prevent.
#
# Page sizes are the vendor's own maxima. The page ceilings below exist so a
# pathological account cannot turn one step into an unbounded call loop; they
# are high enough that hitting one means something is wrong rather than large.
_BOARD_PAGE_SIZE = 100
_ITEM_PAGE_SIZE = 500
_MAX_BOARD_PAGES = 50   # 5,000 boards
_MAX_ITEM_PAGES = 50    # 25,000 items on one board


# ------------------------------------------------------- search before create


def _exhausted(what: str, seen: int) -> AdapterError:
    """Refuse rather than create.

    Reaching the page ceiling means we cannot say whether the object exists.
    Creating it anyway is the duplicate; failing terminally sends the step to
    the dead-letter queue with the exact request attached, where a person can
    look and replay. A wrong answer that looks like success is the one outcome
    this file is not allowed to produce.
    """
    return AdapterError(
        ErrorClass.TERMINAL,
        f"monday: could not finish searching {what} after {seen} — refusing to "
        f"create something that may already exist",
    )


async def _find_board(client: VendorClient, name: str) -> dict | None:
    """The natural key for a board is its name within the workspace."""
    for page in range(1, _MAX_BOARD_PAGES + 1):
        data = await _graphql(
            client, _FIND_BOARD, {"limit": _BOARD_PAGE_SIZE, "page": page}
        )
        boards = data.get("boards") or []
        for board in boards:
            if board.get("name") == name:
                return board
        # A short page is the last page — Monday signals the end by returning
        # fewer than asked for, not by an explicit flag.
        if len(boards) < _BOARD_PAGE_SIZE:
            return None
    raise _exhausted("boards", f"{_MAX_BOARD_PAGES * _BOARD_PAGE_SIZE} of them")


async def _find_item(client: VendorClient, board_id: str, name: str) -> dict | None:
    """The natural key for a task is its name within its board.

    Safe here because the workflow generates one task per service line and never
    two with the same title on the same board. A workflow that did would need a
    different natural key, not a different mechanism.
    """
    cursor: str | None = None
    for _ in range(_MAX_ITEM_PAGES):
        data = await _graphql(
            client,
            _FIND_ITEM,
            {"boardId": str(board_id), "limit": _ITEM_PAGE_SIZE, "cursor": cursor},
        )
        cursor = None
        for board in data.get("boards") or []:
            page = board.get("items_page") or {}
            for item in page.get("items") or []:
                if item.get("name") == name:
                    return item
            cursor = page.get("cursor") or cursor
        # items_page pages by cursor, and a null cursor is the end of the board.
        if not cursor:
            return None
    raise _exhausted(
        f"board {board_id}", f"{_MAX_ITEM_PAGES * _ITEM_PAGE_SIZE} items"
    )


# ------------------------------------------------------------------- actions


async def create_board_from_template(inputs: dict, ctx) -> Result:
    client = _client()
    name = inputs["name"]

    # Closes the window where the previous attempt's create succeeded but the
    # process died before the ledger write committed.
    if existing := await _find_board(client, name):
        log.info("board '%s' already exists (%s) — adopting it", name, existing["id"])
        return Result(
            output={"board_id": existing["id"], "name": existing["name"], "adopted": True},
            remote_id=str(existing["id"]),
            resource_type="board",
            calls=client.calls,
        )

    data = await _graphql(
        client,
        _CREATE_BOARD,
        {"name": name, "templateId": inputs.get("template_id")},
    )
    board = data["create_board"]
    return Result(
        output={"board_id": board["id"], "name": board["name"]},
        remote_id=str(board["id"]),
        resource_type="board",
        calls=client.calls,
    )


async def create_item(inputs: dict, ctx) -> Result:
    columns = get_agency_config().get("monday", {}).get("columns", {})
    column_values: dict = {}

    if owner := inputs.get("owner"):
        # Monday's people column wants a structured value, not a bare id.
        column_values[columns.get("owner", "person")] = {
            "personsAndTeams": [{"id": owner, "kind": "person"}]
        }
    if (due_in_days := inputs.get("due_in_days")) is not None:
        # UTC rather than host-local: a due date must not depend on which
        # machine the worker happens to be running on.
        due = datetime.now(timezone.utc).date() + timedelta(days=int(due_in_days))
        column_values[columns.get("due_date", "date")] = {"date": due.isoformat()}
    if status := inputs.get("status"):
        column_values[columns.get("status", "status")] = {"label": status}

    client = _client()
    board_id = str(inputs["board_id"])
    name = inputs["name"]

    if existing := await _find_item(client, board_id, name):
        log.info("item '%s' already on board %s (%s)", name, board_id, existing["id"])
        return Result(
            output={"item_id": existing["id"], "name": existing["name"], "adopted": True},
            remote_id=str(existing["id"]),
            resource_type="item",
            calls=client.calls,
        )

    data = await _graphql(
        client,
        _CREATE_ITEM,
        {
            "boardId": board_id,
            "groupId": inputs.get("group", "topics"),
            "name": name,
            # Encoded as a string on purpose — see the module docstring.
            "columnValues": json.dumps(column_values),
        },
    )
    item = data["create_item"]
    return Result(
        output={"item_id": item["id"], "name": item["name"]},
        remote_id=str(item["id"]),
        resource_type="item",
        calls=client.calls,
    )


ACTIONS = {
    "create_board_from_template": create_board_from_template,
    "create_item": create_item,
}
