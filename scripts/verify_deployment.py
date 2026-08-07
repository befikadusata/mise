#!/usr/bin/env python3
"""Check that a deployed Mise is actually working before the link goes out.

    python scripts/verify_deployment.py --url https://mise-xxxx.onrender.com

Everything this asserts is something that has silently broken at least once
while building the thing: demo data that didn't seed because the disk was
ephemeral, a mock server that wasn't reachable because it was a second container
that had gone to sleep, and a report that generated beautifully from a template
because the model's API key was never set.

It is deliberately read-mostly. It sends two signed webhooks, uploads one small
file, and generates two reports — all against mocked vendors — then asserts on
what came back. Anything it cannot verify it says it cannot verify, rather than
passing quietly.

It also runs clean against `make verify-deploy` with no arguments, which points
at localhost. That is not a detail: a verifier whose own default target comes
back red teaches the person running it to discount the output, which is the one
thing this file cannot afford. So the webhook secret falls back through
`--secret`, `WEBHOOK_SECRET`, and then the two stock defaults; and the check for
the embedded mock mount skips with a reason on a deployment that does not use
one, rather than failing a correct system.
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
from datetime import datetime, timezone

GREEN, RED, YELLOW, BLUE, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[34m", "\033[2m", "\033[1m", "\033[0m"
)

PASS, FAIL, WARN = f"{GREEN}[PASS]{RESET}", f"{RED}[FAIL]{RESET}", f"{YELLOW}[WARN]{RESET}"
SKIP = f"{BLUE}[SKIP]{RESET}"

_failures = 0


def _line(mark: str, label: str, note: str) -> None:
    print(f"  {mark} {label:<52} {DIM}{note}{RESET}")


def check(ok: bool, label: str, detail: str = "", hint: str = "") -> bool:
    """`detail` is shown on success, `hint` on failure — a passing line that
    prints the advice for a failure reads as though it half-failed."""
    global _failures
    if not ok:
        _failures += 1
    _line(PASS if ok else FAIL, label, detail if ok else (hint or detail))
    return ok


def warn(ok: bool, label: str, detail: str = "", hint: str = "") -> bool:
    """Not a failure: 'you probably meant to' advice, which still needs saying."""
    _line(PASS if ok else WARN, label, detail if ok else (hint or detail))
    return ok


def skip(label: str, reason: str) -> None:
    """Not applicable to this target, and said out loud.

    Silence would be worse than either a pass or a fail: a check that vanishes
    is one nobody notices stopped running.
    """
    _line(SKIP, label, reason)


# The two secrets a Mise ends up with when nobody chose one: the compose default
# and the value render.yaml ships. Since `make verify-deploy` points at
# localhost unless told otherwise, defaulting to either alone means the most
# invitingly-named target fails against a working system. A wrong signature is
# refused before a run is created, so trying both costs one 401 and no state.
DEV_SECRET = "dev-secret-change-me"
HOSTED_SECRET = "mise-public-demo-secret"


def call(url: str, body: dict | None = None, *, headers: dict | None = None,
         timeout: float = 90.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"_error": exc.read().decode()[:300], "_status": exc.code}
    except Exception as exc:  # noqa: BLE001 — a down host is a result, not a crash
        return {"_error": f"{type(exc).__name__}: {exc}"}


CHECK_CLIENT = {
    "client_name": "Deployment Check Diner",
    "location": "Austin, TX",
    "services": ["social_media_management", "google_business_profile"],
    "primary_contact_email": "check@example.test",
}

# A contractor, because it is the payload that exercises the most: three steps
# skip on their `when:` conditions, and the checklist swaps the I-9 and W-4 for
# a W-9.
CHECK_HIRE = {
    "employee_name": "Deployment Check Hire",
    "role": "Video Producer",
    "department": "video_and_reels",
    "employment_type": "contractor",
    "start_date": "2026-09-01",
    "manager_email": "video@restaurantmediagroup.example",
    "personal_email": "check-hire@example.test",
}


def post_intake(
    url: str, secret: str, payload: dict | None = None, workflow: str = "client_onboarding"
) -> dict:
    """Sign and send one intake webhook.

    Signed over the exact bytes on the wire, which is why the body is built
    once and reused rather than re-serialised: `json.dumps` of a round-tripped
    dict is not guaranteed to reproduce the bytes that were hashed, and the
    resulting 401 would look like a wrong secret.
    """
    body = json.dumps(payload if payload is not None else CHECK_CLIENT).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()

    request = urllib.request.Request(
        f"{url}/webhooks/intake/{workflow}",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Mise-Signature": f"sha256={signature}",
            "X-Mise-Timestamp": timestamp,
            "X-Mise-Event-Id": f"verify-{timestamp}",
            "X-Mise-Source": "deployment-check",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"_error": exc.read().decode()[:300], "_status": exc.code}
    except Exception as exc:  # noqa: BLE001
        return {"_error": f"{type(exc).__name__}: {exc}"}


def candidate_secrets(explicit: str | None) -> list[str]:
    """What to sign with, most specific first.

    An explicit `--secret` or `WEBHOOK_SECRET` is taken at its word — if it is
    wrong, that is the answer and the check should say so. Only when neither is
    given do we fall back to trying both stock defaults, because a verifier that
    fails on its own default target teaches a reviewer to distrust the output.
    """
    if explicit:
        return [explicit]
    if from_env := os.getenv("WEBHOOK_SECRET"):
        return [from_env]
    return [DEV_SECRET, HOSTED_SECRET]


def signed_intake(
    url: str, secrets: list[str], payload: dict | None = None,
    workflow: str = "client_onboarding",
) -> tuple[dict, str | None]:
    """One intake, signed with the first candidate the deployment accepts.

    Returns the last response when every candidate is refused, so the failing
    check still has the deployment's own words to print.
    """
    response: dict = {}
    for secret in secrets:
        response = post_intake(url, secret, payload, workflow)
        # 401 is specifically "I did not like that signature". Anything else —
        # accepted, or a 400 on the payload — means the secret was fine and the
        # result is the one worth reporting.
        if response.get("_status") != 401:
            return response, secret
    return response, None


def previous_month() -> str:
    first = datetime.now(timezone.utc).date().replace(day=1)
    last = first.replace(year=first.year - 1, month=12) if first.month == 1 \
        else first.replace(month=first.month - 1)
    return last.strftime("%Y-%m")


# `waiting` counts as settled here: everything that could run has, and what is
# left is a reminder on the calendar. Waiting for it to leave that state would
# mean waiting two days on a deployment running a real clock.
_SETTLED = ("succeeded", "needs_attention", "failed", "waiting")


def wait_for(url: str, run_id: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = call(f"{url}/api/runs/{run_id}")
        if (detail.get("run") or {}).get("status") in _SETTLED:
            return detail
        time.sleep(1.0)
    return detail


def upload(url: str, run_id: str, document_id: str) -> bool:
    """Post a small file exactly the way the tracker's form does.

    Hand-built multipart rather than a library, for the same reason the rest of
    this script uses `urllib`: the verifier has to run from a clean checkout
    with nothing installed.
    """
    boundary = "mise-verify-boundary"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="file"; filename="deployment-check.pdf"\r\n',
        b"Content-Type: application/pdf\r\n\r\n",
        b"%PDF-1.4 deployment check\n",
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    request = urllib.request.Request(
        f"{url}/onboarding/{run_id}/documents/{document_id}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            # A 303 back to the tracker is success; the flash message carries
            # the refusal when there is one, so the row is what to trust.
            response.read()
    except urllib.error.HTTPError:
        return False
    except Exception:  # noqa: BLE001
        return False

    documents = (call(f"{url}/api/runs/{run_id}").get("documents") or [])
    stored = next((d for d in documents if d["id"] == document_id), {})
    return stored.get("status") == "received" and bool(stored.get("file_ref"))


def wait_for_assist(url: str, run_id: str, document_id: str, timeout: float = 30.0) -> dict:
    """The assist runs on a background task, so it lands after the upload responds."""
    deadline = time.time() + timeout
    assist: dict = {}
    while time.time() < deadline:
        for document in call(f"{url}/api/runs/{run_id}").get("documents") or []:
            if document["id"] == document_id:
                assist = document.get("assist") or {}
        if assist and assist.get("state") != "checking":
            return assist
        time.sleep(1.0)
    return assist


def wait_for_reminder(url: str, run_id: str, timeout: float = 20.0) -> int:
    """How many reminders have gone out, once the first one has had its chance."""
    deadline = time.time() + timeout
    sent = 0
    while time.time() < deadline:
        documents = call(f"{url}/api/runs/{run_id}").get("documents") or []
        sent = max((d["reminders_sent"] for d in documents), default=0)
        if sent:
            return sent
        time.sleep(1.0)
    return sent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="the deployed base URL")
    parser.add_argument("--secret", default=None,
                        help="WEBHOOK_SECRET the deployment was given; falls back to "
                             "the environment, then to the compose and render.yaml "
                             "defaults in turn")
    args = parser.parse_args()
    url = args.url.rstrip("/")
    period = previous_month()
    secrets = candidate_secrets(args.secret)

    print(f"\n{BOLD}Verifying {url}{RESET}")

    # 1 -------------------------------------------------------------------
    # A free instance sleeps after fifteen minutes, so the first request pays
    # a cold start. Timing it is the point: if this is slow, the README's
    # "give it a minute" line is doing real work.
    print(f"\n{BOLD}1. It is awake{RESET}")
    started = time.time()
    health = call(f"{url}/health", timeout=120)
    woke_in = time.time() - started

    if not check("status" in health, "the service responds", health.get("_error", "")):
        print(f"\n{RED}Nothing else can be checked against a host that is down.{RESET}")
        return 1
    check(health.get("status") == "ok", "health is ok", f"cold start {woke_in:.1f}s")
    check(bool(health.get("worker_last_tick_at")), "the worker is ticking",
          str(health.get("worker_last_tick_at")))
    warn(health.get("mock_mode") is True, "vendors are mocked", "MOCK_MODE=true",
         hint="MOCK_MODE=false — this deployment talks to live APIs")

    # 2 -------------------------------------------------------------------
    # No persistent disk means the reports page is empty unless boot seeded it.
    print(f"\n{BOLD}2. Demo data survived the boot{RESET}")
    listing = call(f"{url}/api/reports")
    clients = listing.get("clients") or []
    check(bool(clients), "clients with metrics on file", f"{len(clients)} client/period pair(s)")
    check(any(c["period"] == period for c in clients),
          f"metrics exist for {period}", "seeded relative to today, not frozen in the repo")

    incomplete = [c for c in clients if c["validated"] < c["metrics"]]
    check(bool(incomplete), "one client is deliberately incomplete",
          "the refusal demo needs something to refuse")

    # 3 -------------------------------------------------------------------
    # The whole reason the mock is embedded rather than a second service.
    print(f"\n{BOLD}3. The mock vendor APIs are reachable from inside{RESET}")
    if health.get("mock_embedded"):
        state = call(f"{url}/mock-api/_mock/state")
        check("counts" in state, "mock API answers over the mount",
              state.get("_error", f"{url}/mock-api"))
    else:
        # The local stack runs the mock as its own container, which is the more
        # honest shape and has no mount to answer on. Failing here would be the
        # verifier marking a correct deployment broken.
        skip("mock API answers over the mount",
             "MOCK_EMBEDDED is off — the mock is a sibling container here")

    # 4 -------------------------------------------------------------------
    print(f"\n{BOLD}4. Provisioning runs end to end{RESET}")
    accepted, secret = signed_intake(url, secrets)
    documents: list[dict] = []
    if check("run_id" in accepted, "a signed webhook is accepted",
             f"signed with {secret}" if len(secrets) > 1 else "",
             hint=accepted.get("_error", "")[:80] or "does --secret match WEBHOOK_SECRET?"):
        detail = wait_for(url, accepted["run_id"])
        run = detail.get("run") or {}
        check(run.get("status") in ("succeeded", "waiting"),
              "the onboarding run settles healthy",
              f"{run.get('status')} · {url}/runs/{accepted['run_id']}")
        documents = detail.get("documents") or []

    # 5 -------------------------------------------------------------------
    # The chase is scheduled at D+2/D+5/D+9 and the hosted demo makes a day
    # worth a second, so by now it should have happened. If it hasn't, the
    # deployment is running real days and a reviewer will never see it.
    print(f"\n{BOLD}5. Documents are collected and chased{RESET}")
    check(bool(documents), "a document checklist was opened",
          f"{len(documents)} item(s) for the services bought")

    if documents:
        target = next((d for d in documents if d["required"]), documents[0])
        uploaded = upload(url, accepted["run_id"], target["id"])
        check(uploaded, "an uploaded file is accepted and stored in Drive",
              f"{target['kind']} → Drive",
              hint="the tracker's upload form posts exactly this")

        # The file above is a PDF, so the honest answer is that we could not
        # read it — Mise does not OCR. Both branches are a pass: what must never
        # happen is the row coming back verified by something that is not a
        # person, and that is what the second check is watching.
        assist = wait_for_assist(url, accepted["run_id"], target["id"])
        warn(assist.get("state") == "advised", "the verification assist answered",
             assist.get("headline", ""),
             hint=f"state={assist.get('state') or 'never ran'} — "
                  f"{assist.get('reason', 'the provider may be out of quota')[:60]}")

        row = next(
            (d for d in call(f"{url}/api/runs/{accepted['run_id']}").get("documents") or []
             if d["id"] == target["id"]), {}
        )
        check(row.get("status") == "received" and not row.get("verified_by"),
              "the assist verified nothing",
              f"{target['kind']} is {row.get('status')}, verified_by is empty",
              hint="a machine has signed a document off — this is the one that matters")

        chased = wait_for_reminder(url, accepted["run_id"])
        warn(chased > 0, "the document chase has started", f"{chased} reminder(s) sent",
             hint="SCHEDULE_DAY_SECONDS is unset, so D+2 is two real days away")

    # 6 -------------------------------------------------------------------
    # The claim the second workflow exists to make. A contractor payload skips
    # three steps and gets a different tax form, with no code involved.
    print(f"\n{BOLD}6. The second workflow runs on the same engine{RESET}")
    hire, _ = signed_intake(url, [secret] if secret else secrets,
                            CHECK_HIRE, "employee_onboarding")
    if check("run_id" in hire, "an employee intake is accepted", hire.get("_error", "")[:80]):
        detail = wait_for(url, hire["run_id"])
        run = detail.get("run") or {}
        skipped = [s["step_key"] for s in detail.get("steps", []) if s["status"] == "skipped"]
        kinds = {d["kind"] for d in detail.get("documents") or []}
        check(run.get("status") in ("succeeded", "waiting"), "the hire's run settles healthy",
              f"{run.get('status')} · {url}/runs/{hire['run_id']}")
        check(len(skipped) == 3, "a contractor's employee-only steps are skipped",
              ", ".join(skipped))
        check("w9" in kinds and not {"i9", "w4"} & kinds,
              "a contractor is asked for a W-9, not an I-9 and W-4",
              ", ".join(sorted(kinds)))

    # 7 -------------------------------------------------------------------
    print(f"\n{BOLD}7. A report generates — and says who wrote it{RESET}")
    requested = call(f"{url}/api/reports", {"client_id": "tonys-pizza", "period": period})
    if check("run_id" in requested, "report requested", requested.get("_error", "")):
        wait_for(url, requested["run_id"])
        reports = (call(f"{url}/api/reports").get("reports") or [])
        report = next((r for r in reports if r["client_id"] == "tonys-pizza"), {})

        check(report.get("status") in ("needs_review", "flagged", "approved"),
              "a draft exists and was checked", str(report.get("status")))
        check(bool((report.get("validation") or {}).get("ok")),
              "the draft passed numeric containment",
              str([f["code"] for f in report.get("flags") or []]))

        # The one that catches a deployment nobody gave a key to. Not a
        # failure — both template drafters are legitimate, and the fallback
        # engaging is the system working — but you should know before sending
        # someone the link that the "AI feature" is currently a template.
        driver = report.get("driver")
        wrote_it = f"{driver} / {report.get('model')}"
        warn(driver not in ("mock", "offline_drafter"), "a language model wrote it", wrote_it,
             hint=report.get("fallback_reason") or f"{wrote_it} — set LLM_API_KEY for a real one")

    # 8 -------------------------------------------------------------------
    print(f"\n{BOLD}8. The refusal still refuses{RESET}")
    blocked = call(f"{url}/api/reports", {"client_id": "the-copper-kettle", "period": period})
    if check("run_id" in blocked, "report requested for the incomplete client",
             blocked.get("_error", "")):
        detail = wait_for(url, blocked["run_id"])
        steps = {s["step_key"]: s for s in detail.get("steps", [])}
        gate, draft = steps.get("metrics_gate", {}), steps.get("draft", {})
        check(gate.get("status") == "failed", "the metrics gate refused",
              (gate.get("error_message") or "")[:70])
        check(draft.get("attempt") == 0, "the model was never called",
              f"draft step is {draft.get('status')} on attempt {draft.get('attempt')}")

    # 9 -------------------------------------------------------------------
    print(f"\n{BOLD}9. Operational counters{RESET}")
    metrics = call(f"{url}/metrics")
    check("runs_total" in metrics, "/metrics answers", "")
    budget = (metrics.get("rate_budget") or {}).get("llm") or {}
    if budget:
        print(f"  {DIM}      LLM tokens left this minute: "
              f"{budget.get('tokens_remaining_this_minute')} / "
              f"{budget.get('token_limit_per_minute')}{RESET}")
    print(f"  {DIM}      open dead letters: {metrics.get('dead_letters_open')}"
          f" · reports: {metrics.get('reports_total')}{RESET}")

    print()
    if _failures:
        print(f"{RED}{_failures} check(s) failed — do not send this link yet.{RESET}\n")
        return 1
    print(f"{GREEN}Everything checked out.{RESET} {DIM}Warnings above are worth a "
          f"look but are not failures.{RESET}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
