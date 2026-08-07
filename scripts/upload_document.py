#!/usr/bin/env python3
"""Upload a document the way a client would, and print what the assist made of it.

    python scripts/upload_document.py                      # a correct, signed form
    python scripts/upload_document.py --variant unsigned   # the one worth catching
    python scripts/upload_document.py --variant wrong      # a menu where a W-4 was asked for
    python scripts/upload_document.py --variant scan       # a PDF: no OCR, so no claim

The point of the four variants is that the *hint changes* and the *status does
not*. Every one of these lands in `received`, waiting for a person, whatever the
model thought — the assist moves nobody's paperwork (app/verification.py).
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

# A minimal PDF header. Enough for the extractor to recognise bytes it must not
# pretend to have read — which is the whole point of the `scan` variant.
PDF_BYTES = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n%%EOF\n"

WRONG_DOCUMENT = """Casa Verde Cantina — Dinner Menu

Starters
  Queso fundido with chorizo .......... 11
  Street corn, lime and cotija ........ 9

Mains
  Carnitas plate ...................... 21
  Mole poblano, chicken ............... 23
"""


def sample(label: str, subject: str, variant: str) -> tuple[str, bytes, str]:
    """(filename, bytes, content_type) for one of the four demo uploads."""
    if variant == "scan":
        return "scan_0431.pdf", PDF_BYTES, "application/pdf"
    if variant == "wrong":
        return "dinner_menu.txt", WRONG_DOCUMENT.encode(), "text/plain"

    body = [
        label,
        "Restaurant Media Group",
        "",
        f"Submitted by: {subject}",
        "Tax year: 2026",
        "",
        "I confirm the details above are complete and correct to the best of my",
        "knowledge, and I am authorised to provide them.",
        "",
    ]
    if variant != "unsigned":
        body += [f"Signature: {subject}", "Date: 2026-08-07"]
    else:
        # The failure this feature exists to catch early: everything looks
        # right, the signature line was never filled in, and nobody notices
        # until somebody opens the folder on Friday.
        body += ["Signature: ______________________", "Date: ______________________"]

    slug = "".join(c if c.isalnum() else "_" for c in label.lower())[:40].strip("_")
    return f"{slug}.txt", "\n".join(body).encode(), "text/plain"


def multipart(filename: str, content: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----mise{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def get(url: str):
    with urllib.request.urlopen(url) as response:
        return json.load(response)


def pick(base: str, run_id: str | None, kind: str | None) -> tuple[str, dict]:
    """The run and document to send. Defaults to the newest open collection."""
    run_ids = [run_id] if run_id else [run["id"] for run in get(f"{base}/api/runs")["runs"]]
    for candidate in run_ids:
        documents = get(f"{base}/api/runs/{candidate}").get("documents") or []
        outstanding = [
            doc
            for doc in documents
            if doc["status"] in ("pending", "rejected") and (not kind or doc["kind"] == kind)
        ]
        if outstanding:
            return candidate, outstanding[0]
    raise SystemExit(
        "No outstanding document found. Start a collection first: make demo-employee"
    )


def assist_for(base: str, run_id: str, document_id: str, timeout: float = 20.0) -> dict | None:
    """Wait for the background check to land. It runs after the upload responds."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for doc in get(f"{base}/api/runs/{run_id}").get("documents") or []:
            if doc["id"] == document_id:
                assist = doc.get("assist")
                if assist and assist.get("state") != "checking":
                    return assist
        time.sleep(0.5)
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.getenv("MISE_URL", "http://localhost:8080"))
    parser.add_argument("--run", help="run id; default is the newest open collection")
    parser.add_argument("--kind", help="document kind, e.g. w4; default is the first outstanding")
    parser.add_argument(
        "--variant", default="good", choices=("good", "unsigned", "wrong", "scan")
    )
    args = parser.parse_args()

    base = args.url.rstrip("/")
    run_id, document = pick(base, args.run, args.kind)
    subject = get(f"{base}/api/runs/{run_id}")["run"].get("subject_ref") or "the client"

    filename, content, content_type = sample(document["label"], subject, args.variant)
    content_type = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    body, header = multipart(filename, content, content_type)

    request = urllib.request.Request(
        f"{base}/onboarding/{run_id}/documents/{document['id']}",
        data=body,
        headers={"Content-Type": header},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        print(f"{exc.code}  {exc.read().decode()[:300]}")
        return 1

    print(f"{status}  uploaded {filename} as “{document['label']}” ({args.variant})")

    assist = assist_for(base, run_id, document["id"])
    if not assist:
        print("  assist: still checking — see the run page")
        return 0

    print(f"  assist: {assist['headline']}")
    verdict = assist.get("verdict") or {}
    if verdict.get("summary"):
        print(f"          {verdict['summary']}")
    for concern in verdict.get("concerns") or []:
        print(f"          · {concern}")
    for note in assist.get("guard") or []:
        print(f"  guard:  {note}")
    if assist.get("reason"):
        print(f"  reason: {assist['reason']}")

    # The line that matters. Whatever the model said, the document is exactly as
    # unverified as it was before the check ran.
    print(f"  status: {document['kind']} is 'received' — a person still signs it off")
    print(f"\n  {base}/runs/{run_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
