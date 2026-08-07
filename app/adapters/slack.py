"""Slack adapter — provisioning only.

Slack does the channel, the invitations, and the kickoff post. Alerting goes
through Telegram instead, because a bot token takes sixty seconds and a Slack
workspace does not (docs/adr/0007-open-source-stack.md).

Slack is the one vendor here that helps with idempotency: creating a channel
that already exists returns `name_taken`, which is a successful outcome dressed
as an error — the channel we wanted exists and we can look up its ID.
"""

from __future__ import annotations

from .base import AdapterError, ErrorClass, Result, VendorClient

# Slack returns HTTP 200 with {"ok": false, "error": "..."} on failure.
_RETRYABLE = {"service_unavailable", "internal_error", "fatal_error", "request_timeout"}
_AUTH = {"invalid_auth", "not_authed", "token_revoked", "missing_scope", "account_inactive"}
_BENIGN = {"name_taken", "already_in_channel"}

# Slack's own guidance for `conversations.list`: page sizes much above 200 are
# what produce timeouts rather than results. The ceiling bounds the walk at
# 10,000 channels, which is far past any workspace this runs in — reaching it
# means something is wrong, not large.
_PAGE_SIZE = 200
_MAX_PAGES = 50


def _classify_body(status: int, body) -> None:
    if not isinstance(body, dict) or body.get("ok"):
        return

    error = body.get("error", "unknown_error")
    if error in _BENIGN:
        return  # handled by the caller as a success path
    if error == "ratelimited":
        raise AdapterError(
            ErrorClass.RATE_LIMITED, "slack ratelimited", retry_after=None, status=status
        )
    if error in _AUTH:
        raise AdapterError(ErrorClass.AUTH, f"slack: {error}", status=status)
    if error in _RETRYABLE:
        raise AdapterError(ErrorClass.RETRYABLE, f"slack: {error}", status=status)
    raise AdapterError(ErrorClass.TERMINAL, f"slack: {error}", status=status)


def _client() -> VendorClient:
    return VendorClient(adapter="slack", body_classifier=_classify_body)


async def create_channel(inputs: dict, ctx) -> Result:
    client = _client()
    name = inputs["name"]

    body = await client.request("POST", "/conversations.create", json={"name": name})

    adopted = False
    if not body.get("ok") and body.get("error") == "name_taken":
        # Not a failure: the channel we wanted exists. Resolve its ID and carry
        # on as though we had just created it.
        body = await _lookup_channel(client, name)
        adopted = True

    channel = body["channel"]
    invited: list[str] = []
    if users := inputs.get("invite"):
        invited = await _invite(client, channel["id"], users)

    return Result(
        output={
            "channel_id": channel["id"],
            "name": channel["name"],
            "invited": invited,
            "adopted": adopted,
        },
        remote_id=channel["id"],
        resource_type="channel",
        calls=client.calls,
    )


async def _lookup_channel(client: VendorClient, name: str) -> dict:
    """Walk `conversations.list` until the channel turns up or the pages run out.

    A single page was the original shape and it was wrong: `name_taken` is
    Slack telling us the channel exists, so failing to find it in the first page
    means we report a channel that does exist as unlistable. Slack pages by
    cursor and recommends no more than 200 per request — asking for 1,000 is the
    documented way to get a timeout instead of an answer.
    """
    cursor = ""
    for _ in range(_MAX_PAGES):
        params: dict = {"limit": _PAGE_SIZE, "exclude_archived": "true"}
        if cursor:
            params["cursor"] = cursor
        body = await client.request("GET", "/conversations.list", params=params)

        for channel in body.get("channels") or []:
            if channel["name"] == name:
                return {"ok": True, "channel": channel}

        cursor = (body.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break

    raise AdapterError(
        ErrorClass.TERMINAL, f"slack said name_taken for '{name}' but it is not listable"
    )


async def _invite(client: VendorClient, channel_id: str, users: list[str]) -> list[str]:
    """Invite by email, resolving each to a user ID first.

    Workflow YAML names people by email because that is what a non-engineer can
    maintain; Slack's API wants opaque user IDs.
    """
    resolved: list[str] = []
    for email in users:
        body = await client.request("GET", "/users.lookupByEmail", params={"email": email})
        if body.get("ok"):
            resolved.append(body["user"]["id"])

    if resolved:
        await client.request(
            "POST",
            "/conversations.invite",
            json={"channel": channel_id, "users": ",".join(resolved)},
        )
    return resolved


async def post_message(inputs: dict, ctx) -> Result:
    client = _client()
    body = await client.request(
        "POST",
        "/chat.postMessage",
        json={"channel": inputs["channel"], "text": inputs["text"]},
    )
    return Result(
        output={"ts": body.get("ts"), "channel": body.get("channel")},
        calls=client.calls,
    )


ACTIONS = {
    "create_channel": create_channel,
    "post_message": post_message,
}
