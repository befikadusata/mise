#!/usr/bin/env python3
"""Request a monthly report and wait for the verdict.

    python scripts/generate_report.py                       # a client with complete metrics
    python scripts/generate_report.py --client the-copper-kettle
    python scripts/generate_report.py --hallucinate         # make the model invent a number

The last one is the demo worth watching. It tells the mock model to fabricate a
figure and cite an industry average — the two things a real model gets wrong in
client-facing copy — and the deterministic check catches both and flags the
draft instead of filing it for review.

Nothing here is model-dependent: the same check runs against Ollama and Groq.
That is the point of doing containment with arithmetic rather than with a
second model.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

GREEN, RED, YELLOW, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m"
)


def previous_month() -> str:
    first = datetime.now(timezone.utc).date().replace(day=1)
    last = first.replace(year=first.year - 1, month=12) if first.month == 1 \
        else first.replace(month=first.month - 1)
    return last.strftime("%Y-%m")


def call(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode(), "status": exc.code}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--mock-url", default="http://localhost:8081")
    parser.add_argument("--client", default="tonys-pizza")
    parser.add_argument("--name", default=None)
    parser.add_argument("--period", default=None)
    parser.add_argument("--hallucinate", action="store_true",
                        help="make the mock model invent a number, and watch the check catch it")
    args = parser.parse_args()

    period = args.period or previous_month()

    if args.hallucinate:
        call(f"{args.mock_url}/_mock/failures",
             {"target": "llm.generate", "mode": "fabricate", "times": 1})
        print(f"{DIM}mock model told to fabricate a number on its next call{RESET}")

    print(f"{BOLD}Requesting the {period} report for {args.name or args.client}{RESET}")
    # No name unless one was given: the server resolves it from the metrics,
    # which is where the client's real name arrived from.
    response = call(f"{args.url}/api/reports",
                    {"client_id": args.client, "client_name": args.name or "",
                     "period": period})
    if "run_id" not in response:
        print(f"{RED}request rejected:{RESET} {response}")
        return 1

    run_id = response["run_id"]
    print(f"{DIM}run {run_id} ({response['status']}){RESET}")

    detail = _wait(args.url, run_id)
    steps = {s["step_key"]: s for s in detail.get("steps", [])}

    for key in ("metrics_gate", "draft", "review_gate"):
        step = steps.get(key, {})
        state = step.get("status", "?")
        colour = {"succeeded": GREEN, "failed": RED}.get(state, YELLOW)
        detail_text = step.get("error_message") or ""
        print(f"  {colour}{state:<10}{RESET} {key}  {DIM}{detail_text[:110]}{RESET}")

    report_id = ((steps.get("metrics_gate", {}).get("output")) or {}).get("report_id")
    if not report_id:
        print(f"\n{YELLOW}No report was produced — the run stopped at the metrics gate.{RESET}")
        print(f"{DIM}That is the intended behaviour: see the dead letter at "
              f"{args.url}/runs/{run_id}{RESET}")
        return 0

    report = call(f"{args.url}/api/reports/{report_id}")
    if not report.get("output_text"):
        # The gate passed but the model step did not produce anything. Say so:
        # "passed validation" on a report with no text would be the script
        # lying in exactly the direction this whole feature is built to avoid.
        print(f"\n{RED}No draft was produced.{RESET} The run is at "
              f"{args.url}/runs/{run_id}")
        return 1

    flags = report.get("flags") or []
    verdict = f"{RED}FLAGGED{RESET}" if flags else f"{GREEN}passed validation{RESET}"
    print(f"\nReport {report['status']} — {verdict}")
    for flag in flags:
        print(f"  {RED}!{RESET} {flag['code']}: {flag['message']}")
        if flag.get("evidence"):
            print(f"    {DIM}“{flag['evidence']}”{RESET}")

    print(f"\n{DIM}Review it: {args.url}/reports/{report_id}{RESET}")
    return 0


#: Nothing more will happen without a person. `needs_attention` counts: a step
#: that dead-lettered leaves its dependents `pending` *forever* — correctly, so
#: that a replay can let them proceed — so waiting for an empty pending list
#: would wait for something that is never coming.
_SETTLED = ("succeeded", "needs_attention", "failed")


def _wait(url: str, run_id: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = call(f"{url}/api/runs/{run_id}")
        if (detail.get("run") or {}).get("status") in _SETTLED:
            return detail
        time.sleep(0.5)
    return detail


if __name__ == "__main__":
    sys.exit(main())
