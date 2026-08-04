#!/usr/bin/env python3
"""Sign and POST an intake webhook — the same way Typeform would.

    python scripts/send_intake.py                        # a default demo client
    python scripts/send_intake.py --file payload.json
    python scripts/send_intake.py --repeat 5             # prove redelivery is a no-op

`--repeat` sends the *same* event ID concurrently, which is the interesting
case: it should produce one run and four `duplicate` responses.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_PAYLOAD = {
    "client_name": "Tony's Pizza & Grill",
    "location": "Austin, TX",
    "services": [
        "social_media_management",
        "food_photography",
        "google_business_profile",
    ],
    "primary_contact_email": "tony@tonyspizza.example",
}


def post(url: str, payload: dict, secret: str, event_id: str) -> tuple[int, str]:
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()

    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Mise-Signature": f"sha256={signature}",
            "X-Mise-Timestamp": timestamp,
            "X-Mise-Event-Id": event_id,
            "X-Mise-Source": "typeform",
        },
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.getenv("MISE_URL", "http://localhost:8080"))
    parser.add_argument("--workflow", default="client_onboarding")
    parser.add_argument("--secret", default=os.getenv("WEBHOOK_SECRET", "dev-secret-change-me"))
    parser.add_argument("--file", help="JSON payload file; omit for the demo client")
    parser.add_argument("--event-id", default=None)
    parser.add_argument("--repeat", type=int, default=1, help="concurrent redeliveries")
    args = parser.parse_args()

    payload = json.loads(Path(args.file).read_text()) if args.file else DEFAULT_PAYLOAD
    event_id = args.event_id or f"demo-{int(time.time())}"
    url = f"{args.url.rstrip('/')}/webhooks/intake/{args.workflow}"

    with ThreadPoolExecutor(max_workers=args.repeat) as pool:
        results = list(
            pool.map(lambda _: post(url, payload, args.secret, event_id), range(args.repeat))
        )

    for status, text in results:
        print(f"{status}  {text}")

    accepted = sum(1 for status, _ in results if status == 202)
    if args.repeat > 1:
        print(f"\n{accepted} run(s) created from {args.repeat} deliveries "
              f"of event '{event_id}' — expected exactly 1.")
        return 0 if accepted == 1 else 1
    return 0 if accepted == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
