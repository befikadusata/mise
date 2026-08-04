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

import json as jsonlib
import logging

from .base import Result, VendorClient

log = logging.getLogger("mise.adapters.drive")

FOLDER_MIME = "application/vnd.google-apps.folder"

# Fixed rather than random: a boundary only has to not occur in the body, and a
# constant one makes the recorded request reproducible in a bug report.
_BOUNDARY = "mise-upload-boundary"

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


async def create_folder(inputs: dict, ctx) -> Result:
    """Create a folder and its standard subfolder structure.

    Used by both workflows: a client folder and a personnel folder differ only
    in the names they are given, which is the whole argument for keeping this
    generic and letting the YAML say what it is for.
    """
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


async def upload_file(inputs: dict, ctx) -> Result:
    """Upload one file into a folder — Drive's multipart upload, in one call.

    Not a workflow step: this runs synchronously from the document upload
    endpoint, because the person who can re-pick the file is standing in front
    of the page right now (docs/adr/0009-documents-and-scheduled-steps.md). It
    is an adapter action all the same, so it goes through the same seam, the
    same classification and the same audit recording as everything else.
    """
    client = _client()
    data: bytes = inputs["content"]
    metadata = {"name": inputs["name"], "parents": [inputs["folder_id"]]}

    body = await client.request(
        "POST",
        "/upload/drive/v3/files",
        params={**_SHARED_DRIVE_PARAMS, "uploadType": "multipart", "fields": _FIELDS},
        headers={"Content-Type": f"multipart/related; boundary={_BOUNDARY}"},
        content=_multipart(metadata, data, inputs.get("content_type", "application/octet-stream")),
        # The file itself never reaches the attempt row — its name and size do,
        # which is what you actually need when an upload goes wrong.
        record={"metadata": metadata, "bytes": len(data), "content_type": inputs.get("content_type")},
    )

    return Result(
        output={
            "file_id": body["id"],
            "name": body.get("name"),
            "url": body.get("webViewLink"),
        },
        # Deliberately not written to the ledger. Two uploads of the same
        # document are two real files — the second one is usually the corrected
        # version, and deduplicating them would silently discard it.
        calls=client.calls,
    )


def _multipart(metadata: dict, data: bytes, content_type: str) -> bytes:
    """Drive's `multipart/related` upload body: JSON metadata, then the bytes."""
    return b"".join(
        [
            f"--{_BOUNDARY}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
            jsonlib.dumps(metadata).encode(),
            f"\r\n--{_BOUNDARY}\r\nContent-Type: {content_type}\r\n\r\n".encode(),
            data,
            f"\r\n--{_BOUNDARY}--\r\n".encode(),
        ]
    )


ACTIONS = {
    "create_folder": create_folder,
    # The original name, kept as an alias: runs created against it are still
    # replayable, and the rename was ours to make, not something a deployment
    # with its own workflow files should have to notice.
    "create_client_folder": create_folder,
    "upload_file": upload_file,
}
