#!/usr/bin/env python3
"""Post a form submission the way the form vendor actually would.

    python scripts/send_form.py                          # Typeform, client onboarding
    python scripts/send_form.py --provider google_forms
    python scripts/send_form.py --unmapped               # tick an option nobody configured

The payload here is a real Typeform `form_response` — nested answers, values
keyed by answer type, prose option labels — not the canonical shape
`/webhooks/intake` wants. That difference is the entire reason
`app/forms.py` exists, so faking it with a flat dict would demo nothing.

`--unmapped` is the interesting run: it adds a service label that has no entry
in the mapping and expects a 400 naming it, because the alternative is a client
who bought a service that no task was ever created for.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


def typeform_payload(event_id: str, services: list[str]) -> dict:
    return {
        "event_id": event_id,
        "event_type": "form_response",
        "form_response": {
            "form_id": "Kx7QpL2m",
            "token": event_id,
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "answers": [
                {
                    "field": {"id": "nR4vTz", "ref": "client_name", "type": "short_text"},
                    "type": "text",
                    "text": "Tony's Pizza & Grill",
                },
                {
                    "field": {"id": "bK9wQe", "ref": "location", "type": "short_text"},
                    "type": "text",
                    "text": "Austin, TX",
                },
                {
                    "field": {"id": "mF2xCv", "ref": "primary_contact_email", "type": "email"},
                    "type": "email",
                    "email": "tony@tonyspizza.example",
                },
                {
                    "field": {"id": "pL8jHn", "ref": "services", "type": "multiple_choice"},
                    "type": "choices",
                    # Prose, exactly as a respondent ticked it. The workflow's
                    # `when:` tests slugs; the bridge is what closes that gap.
                    "choices": {"labels": services},
                },
            ],
        },
    }


def google_forms_payload(event_id: str, services: list[str]) -> dict:
    """What the Apps Script sender posts — flat, keyed by question title."""
    return {
        "event_id": event_id,
        "answers": {
            "Restaurant name": "Tony's Pizza & Grill",
            "City and state": "Austin, TX",
            "Best email for your main contact": "tony@tonyspizza.example",
            "Which services are you signing up for?": services,
        },
    }


def typeform_headers(body: bytes, secret: str) -> dict:
    """Typeform signs the raw body and base64-encodes it. No timestamp."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return {"Typeform-Signature": f"sha256={base64.b64encode(digest).decode()}"}


def mise_headers(body: bytes, secret: str) -> dict:
    """Apps Script can compute this one, so Google Forms uses Mise's scheme."""
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return {"X-Mise-Signature": f"sha256={signature}", "X-Mise-Timestamp": timestamp}


PROVIDERS = {
    "typeform": (typeform_payload, typeform_headers, "TYPEFORM_SECRET", "typeform-secret"),
    "google_forms": (google_forms_payload, mise_headers, "WEBHOOK_SECRET", "dev-secret-change-me"),
}

SERVICES = ["Social Media Management", "Food Photography", "Google Business Profile"]


def post(url: str, body: bytes, headers: dict) -> tuple[int, str]:
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", **headers}
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.getenv("MISE_URL", "http://localhost:8080"))
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="typeform")
    parser.add_argument("--workflow", default="client_onboarding")
    parser.add_argument("--secret", default=None, help="defaults to the provider's env var")
    parser.add_argument("--event-id", default=None)
    parser.add_argument(
        "--unmapped",
        action="store_true",
        help="add an option with no mapping entry — expect a 400 naming it",
    )
    args = parser.parse_args()

    build, sign, env_var, fallback = PROVIDERS[args.provider]
    secret = args.secret or os.getenv(env_var, fallback)

    services = [*SERVICES, "Drone Videography"] if args.unmapped else list(SERVICES)
    event_id = args.event_id or f"{args.provider}-{uuid.uuid4().hex[:10]}"

    body = json.dumps(build(event_id, services)).encode()
    url = f"{args.url.rstrip('/')}/forms/{args.provider}/{args.workflow}"
    status, text = post(url, body, sign(body, secret))
    print(f"{status}  {text}")

    if args.unmapped:
        # The rejection *is* the pass. A 202 here would mean a service was
        # bought, silently dropped, and never provisioned.
        if status == 400 and "Drone Videography" in text:
            print("\nRejected by name, as intended — nothing was half-onboarded.")
            return 0
        print("\nExpected a 400 naming the unmapped option.")
        return 1

    return 0 if status == 202 else 1


if __name__ == "__main__":
    sys.exit(main())
