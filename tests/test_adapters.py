"""Error classification, and the paging behind search-before-create.

These are the tests that matter most in the adapter layer, because
classification decides whether a failure is retried, deferred, or dead-lettered
— and two of the three vendors report failure with HTTP 200.

The second half is about the other way this layer can be wrong quietly. Neither
Monday nor Slack offers a name filter, so every "does this already exist?" is a
client-side scan, and a scan that stops at the first page answers "no" for
anything past it — which is a duplicate client board, created by the code whose
job is to prevent one.
"""

from __future__ import annotations

import pytest

from app.adapters import monday, slack
from app.adapters.base import AdapterError, ErrorClass


def _raised(classifier, status, body) -> AdapterError:
    with pytest.raises(AdapterError) as exc:
        classifier(status, body)
    return exc.value


# ------------------------------------------------------------------- monday


def test_monday_graphql_error_arrives_as_http_200():
    """Status-code checking alone would record this as a success."""
    error = _raised(monday._classify_body, 200, {"errors": [{"message": "bad column"}]})
    assert error.error_class == ErrorClass.TERMINAL


def test_monday_complexity_limit_is_rate_limited_with_the_vendors_delay():
    error = _raised(
        monday._classify_body,
        200,
        {
            "errors": [{"message": "Complexity budget exhausted"}],
            "error_code": "ComplexityException",
            "retry_in_seconds": 17,
        },
    )
    assert error.error_class == ErrorClass.RATE_LIMITED
    # Honour the number the API gave us, not a curve we invented.
    assert error.retry_after == 17


def test_monday_success_body_passes():
    monday._classify_body(200, {"data": {"create_item": {"id": "1"}}})


# -------------------------------------------------------------------- slack


def test_slack_failure_arrives_as_http_200():
    error = _raised(slack._classify_body, 200, {"ok": False, "error": "invalid_name"})
    assert error.error_class == ErrorClass.TERMINAL


def test_slack_name_taken_is_not_a_failure():
    """The one genuinely useful idempotency signal any of these vendors gives us."""
    slack._classify_body(200, {"ok": False, "error": "name_taken"})


@pytest.mark.parametrize(
    "error_code,expected",
    [
        ("ratelimited", ErrorClass.RATE_LIMITED),
        ("invalid_auth", ErrorClass.AUTH),
        ("missing_scope", ErrorClass.AUTH),
        ("internal_error", ErrorClass.RETRYABLE),
        ("channel_not_found", ErrorClass.TERMINAL),
    ],
)
def test_slack_error_classification(error_code, expected):
    assert _raised(slack._classify_body, 200, {"ok": False, "error": error_code}).error_class == expected


def test_auth_failures_are_distinct_from_terminal():
    """A bad token is an ops problem, not a data problem — it should page
    someone rather than sit in a dead-letter queue."""
    assert (
        _raised(slack._classify_body, 200, {"ok": False, "error": "token_revoked"}).error_class
        != ErrorClass.TERMINAL
    )


# ------------------------------------------------- search before create: paging


class _Pages:
    """A vendor with more objects than fit in one page.

    Stands in for `VendorClient.request` so the adapter's own paging loop is
    what is under test, rather than the mock server's.
    """

    def __init__(self, names: list[str], page_size: int):
        self.names = names
        self.page_size = page_size
        self.requests: list[dict] = []


def _monday_boards(pages: _Pages):
    async def request(self, method, path, *, json=None, **kwargs):
        variables = json["variables"]
        pages.requests.append(variables)
        page = variables["page"]
        start = (page - 1) * pages.page_size
        window = pages.names[start:start + pages.page_size]
        return {
            "data": {"boards": [{"id": f"brd_{n}", "name": n} for n in window]}
        }

    return request


def _monday_items(pages: _Pages):
    async def request(self, method, path, *, json=None, **kwargs):
        variables = json["variables"]
        pages.requests.append(variables)
        start = int(variables.get("cursor") or 0)
        window = pages.names[start:start + pages.page_size]
        end = start + len(window)
        return {
            "data": {
                "boards": [
                    {
                        "items_page": {
                            "cursor": str(end) if end < len(pages.names) else None,
                            "items": [{"id": f"itm_{n}", "name": n} for n in window],
                        }
                    }
                ]
            }
        }

    return request


@pytest.mark.asyncio
async def test_a_board_past_the_first_page_is_still_found(monkeypatch):
    """The bug this replaces: board 250 of 300 came back as "does not exist",
    and the create it was guarding ran."""
    pages = _Pages([f"board-{i}" for i in range(300)], monday._BOARD_PAGE_SIZE)
    monkeypatch.setattr(monday.VendorClient, "request", _monday_boards(pages))

    found = await monday._find_board(monday._client(), "board-250")

    assert found["name"] == "board-250"
    assert [r["page"] for r in pages.requests] == [1, 2, 3]


@pytest.mark.asyncio
async def test_the_scan_stops_at_the_short_page_rather_than_the_ceiling(monkeypatch):
    """A missing board must cost one walk of the workspace, not fifty."""
    pages = _Pages([f"board-{i}" for i in range(120)], monday._BOARD_PAGE_SIZE)
    monkeypatch.setattr(monday.VendorClient, "request", _monday_boards(pages))

    assert await monday._find_board(monday._client(), "nowhere") is None
    assert len(pages.requests) == 2


@pytest.mark.asyncio
async def test_an_unfinishable_search_refuses_instead_of_creating(monkeypatch):
    """The ceiling is reached, so we cannot say the board is absent.

    Terminal on purpose: this goes to the dead-letter queue with the request
    attached, where a person decides. Proceeding would create the duplicate.
    """
    async def request(self, method, path, *, json=None, **kwargs):
        page = json["variables"]["page"]
        return {"data": {"boards": [
            {"id": f"brd_{page}_{i}", "name": f"other-{page}-{i}"}
            for i in range(monday._BOARD_PAGE_SIZE)
        ]}}

    monkeypatch.setattr(monday.VendorClient, "request", request)

    with pytest.raises(AdapterError) as exc:
        await monday.create_board_from_template({"name": "Tony's Pizza"}, None)

    assert exc.value.error_class == ErrorClass.TERMINAL
    assert "refusing to create" in exc.value.message


@pytest.mark.asyncio
async def test_items_are_walked_by_cursor_until_it_comes_back_null(monkeypatch):
    pages = _Pages([f"task-{i}" for i in range(1200)], monday._ITEM_PAGE_SIZE)
    monkeypatch.setattr(monday.VendorClient, "request", _monday_items(pages))

    found = await monday._find_item(monday._client(), "brd_1", "task-1100")

    assert found["name"] == "task-1100"
    # First call sends no cursor; every later one sends the previous reply's.
    assert [r["cursor"] for r in pages.requests] == [None, "500", "1000"]


@pytest.mark.asyncio
async def test_slack_follows_next_cursor_to_the_channel_it_was_told_exists(monkeypatch):
    """`name_taken` means the channel is there. Not finding it in page one and
    reporting it unlistable turns a benign response into a dead letter."""
    pages = _Pages([f"client-{i}" for i in range(450)], slack._PAGE_SIZE)

    async def request(self, method, path, *, params=None, **kwargs):
        pages.requests.append(params)
        start = int(params.get("cursor") or 0)
        window = pages.names[start:start + pages.page_size]
        end = start + len(window)
        return {
            "ok": True,
            "channels": [{"id": f"C{n}", "name": n} for n in window],
            "response_metadata": {"next_cursor": str(end) if end < len(pages.names) else ""},
        }

    monkeypatch.setattr(slack.VendorClient, "request", request)

    body = await slack._lookup_channel(slack._client(), "client-400")

    assert body["channel"]["name"] == "client-400"
    assert [p.get("cursor") for p in pages.requests] == [None, "200", "400"]


def test_unknown_adapter_and_action_are_terminal():
    from app import adapters

    with pytest.raises(AdapterError) as exc:
        adapters.resolve("salesforce", "create")
    assert exc.value.error_class == ErrorClass.TERMINAL

    with pytest.raises(AdapterError, match="unknown action"):
        adapters.resolve("monday", "delete_everything")
