"""Google Drive adapter (Drive v3).

Drive allows duplicate folder names in the same parent, so it gives us nothing
to deduplicate against — the ledger and search-before-create do that work
(docs/05-reliability.md).

The default credential is a **user OAuth token, not a service account**: a
service account has no storage quota of its own, and the usual workaround —
putting the folder in a Shared Drive — requires a paid Workspace plan, which is
out of bounds here (docs/04-integrations.md#google-drive).
"""

from __future__ import annotations

import logging

from .base import Result, VendorClient

log = logging.getLogger("mise.adapters.drive")

FOLDER_MIME = "application/vnd.google-apps.folder"

# Required on every call so the same code works against My Drive and Shared
# Drives without branching.
_SHARED_DRIVE_PARAMS = {"supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}

_FIELDS = "id,name,webViewLink"


def _client() -> VendorClient:
    return VendorClient(adapter="drive")


def _quote(value: str) -> str:
    """Escape a value for Drive's `q` search syntax.

    Not cosmetic: half of RMG's clients have an apostrophe in their name, and an
    unescaped one turns `name = 'Tony's Pizza'` into a syntax error — a terminal
    failure on the very first step for exactly the clients most likely to exist.
    """
    return value.replace("\\", "\\\\").replace("'", "\\'")


async def _find_folder(client: VendorClient, name: str, parent: str | None) -> dict | None:
    """Look for the folder we are about to create.

    Scoped to the parent whenever there is one. The client root folder has no
    parent to scope by, so it matches on name across the drive — acceptable
    because these names are `"<client> — <location>"` and collisions would be a
    duplicate client, which is a problem worth surfacing anyway.
    """
    clauses = [
        f"name = '{_quote(name)}'",
        f"mimeType = '{FOLDER_MIME}'",
        "trashed = false",
    ]
    if parent:
        clauses.append(f"'{_quote(parent)}' in parents")

    body = await client.request(
        "GET",
        "/drive/v3/files",
        params={
            **_SHARED_DRIVE_PARAMS,
            "q": " and ".join(clauses),
            "fields": f"files({_FIELDS})",
            "pageSize": 10,
        },
    )
    files = body.get("files") or []
    return files[0] if files else None


async def _create_folder(client: VendorClient, name: str, parent: str | None) -> dict:
    body = {"name": name, "mimeType": FOLDER_MIME}
    if parent:
        body["parents"] = [parent]
    return await client.request(
        "POST",
        "/drive/v3/files",
        json=body,
        params={**_SHARED_DRIVE_PARAMS, "fields": _FIELDS},
    )


async def _ensure_folder(
    client: VendorClient, name: str, parent: str | None
) -> tuple[dict, bool]:
    """Returns the folder and whether it already existed."""
    if existing := await _find_folder(client, name, parent):
        log.info("folder '%s' already exists (%s) — adopting it", name, existing["id"])
        return existing, True
    return await _create_folder(client, name, parent), False


async def create_client_folder(inputs: dict, ctx) -> Result:
    """Create the client folder and its standard subfolder structure."""
    client = _client()
    root, adopted = await _ensure_folder(client, inputs["name"], inputs.get("parent_id"))

    subfolders: dict[str, str] = {}
    for label in inputs.get("subfolders", []):
        child, _ = await _ensure_folder(client, label, root["id"])
        subfolders[label] = child["id"]

    return Result(
        output={
            "folder_id": root["id"],
            "name": root["name"],
            "url": root.get("webViewLink"),
            "subfolders": subfolders,
            # Surfaced so the dashboard can distinguish "provisioned this" from
            # "found this already there" — they look identical otherwise.
            "adopted": adopted,
        },
        remote_id=root["id"],
        resource_type="folder",
        calls=client.calls,
    )


ACTIONS = {
    "create_client_folder": create_client_folder,
}
