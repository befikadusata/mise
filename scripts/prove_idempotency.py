#!/usr/bin/env python3
"""The scripted proof behind the reliability claims.

    make prove-idempotency

A reliability claim without a test is marketing. This runs the four things that
can each produce a duplicate client board, and asserts that none of them does:

  1. The same webhook delivered five times concurrently.
  2. A vendor failing mid-run, retried until it recovers.
  3. The worker being killed while steps are in flight, then restarted.
  4. An operator replaying the entire run from scratch.

After all four, the mock vendors must hold exactly one board, one channel, one
client folder, and one task per service the client actually bought.

Step 3 needs Docker. Without it the step is skipped and says so — a proof that
quietly drops a case is worse than one that admits it.
"""

from __future__ import annotations

import argparse
import http.client
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from send_intake import DEFAULT_PAYLOAD, post

ROOT = Path(__file__).resolve().parent.parent

GREEN, RED, DIM, BOLD, RESET = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"

_failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> bool:
    mark = f"{GREEN}PASS{RESET}" if condition else f"{RED}FAIL{RESET}"
    print(f"  [{mark}] {label}" + (f"  {DIM}{detail}{RESET}" if detail else ""))
    if not condition:
        _failures.append(label)
    return condition


def heading(text: str) -> None:
    print(f"\n{BOLD}{text}{RESET}")


# ------------------------------------------------------------------ transport


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def post_json(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body or {}).encode()
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"error": exc.read().decode(), "status": exc.code}


def wait_until_settled(url: str, run_id: str, timeout: float = 120.0) -> dict:
    """Settled means no step is pending or running — succeeded, skipped, or dead."""
    deadline = time.time() + timeout
    detail = {}
    while time.time() < deadline:
        try:
            detail = get(f"{url}/api/runs/{run_id}")
        except (OSError, http.client.HTTPException):
            # Expected, and the point: the app is being restarted underneath us.
            # Connection reset, refused, and a truncated response are all just
            # "not back yet".
            time.sleep(0.5)
            continue
        if not any(s["status"] in ("pending", "running") for s in detail["steps"]):
            return detail
        time.sleep(0.5)
    return detail


def vendor_counts(mock_url: str) -> dict:
    return get(f"{mock_url}/_mock/state")["counts"]


# -------------------------------------------------------------------- phases


def phase_dedupe_and_retry(url: str, mock_url: str, secret: str) -> dict:
    heading("1. Concurrent redelivery + a vendor that fails and recovers")

    # Two create_item calls will be rejected with a 500 before the mock starts
    # behaving. Classified `retryable`, so they back off and come back.
    post_json(f"{mock_url}/_mock/failures", {"target": "monday.create_item", "mode": "500", "times": 2})

    event_id = f"proof-{int(time.time())}"
    endpoint = f"{url}/webhooks/intake/client_onboarding"
    # Concurrent, not sequential: sequential redelivery only proves the second
    # request reads the first one's row. The race is the interesting case.
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(
            pool.map(lambda _: post(endpoint, DEFAULT_PAYLOAD, secret, event_id), range(5))
        )

    accepted = [body for status, body in results if status == 202]
    check("5 identical deliveries create exactly 1 run", len(accepted) == 1,
          f"{len(accepted)} accepted, {5 - len(accepted)} duplicate")
    if not accepted:
        raise SystemExit("no run was created — cannot continue")

    run_id = json.loads(accepted[0])["run_id"]
    detail = wait_until_settled(url, run_id)

    retried = [s for s in detail["steps"] if s["attempt"] > 0 and s["status"] == "succeeded"]
    check("the injected failure was retried and recovered", bool(retried),
          ", ".join(f"{s['step_key']} on attempt {s['attempt'] + 1}" for s in retried))
    check("run reached a healthy terminal state", detail["run"]["status"] == "succeeded",
          detail["run"]["status"])

    print(f"  {DIM}vendors now hold: {vendor_counts(mock_url)}{RESET}")
    return detail


def phase_kill_worker(url: str, mock_url: str, secret: str, enabled: bool) -> None:
    heading("2. Worker killed mid-run, then restarted")

    if not enabled:
        print(f"  {DIM}SKIPPED — needs Docker; run inside `docker compose up`{RESET}")
        return

    # A *fresh* run for the same client, not a replay. A replay would
    # short-circuit on the ledger and make no vendor calls at all, so there
    # would be nothing in flight to interrupt — and nothing proved. A new run
    # has a new run_id, so its idempotency keys are new and the ledger cannot
    # help it: this leans entirely on search-before-create.
    before = vendor_counts(mock_url)
    post_json(f"{mock_url}/_mock/latency", {"ms": 400})

    endpoint = f"{url}/webhooks/intake/client_onboarding"
    status, body = post(endpoint, DEFAULT_PAYLOAD, secret, f"crash-{int(time.time())}")
    if status != 202:
        check("a fresh run was accepted", False, body)
        return
    run_id = json.loads(body)["run_id"]

    # Wait for the run to actually be in flight rather than sleeping a fixed
    # interval and hoping. A fixed sleep makes this proof fail on a slow boot
    # and — worse — pass vacuously on a fast one, killing a process that had
    # already finished and calling it crash recovery.
    in_flight: list[str] = []
    deadline = time.time() + 20
    while time.time() < deadline and not in_flight:
        in_flight = [
            s["step_key"] for s in get(f"{url}/api/runs/{run_id}")["steps"]
            if s["status"] == "running"
        ]
        if not in_flight:
            time.sleep(0.2)
    # SIGKILL, not `restart`. A graceful stop lets the worker drain whatever it
    # is holding, which is the case that was never in doubt — the one worth
    # proving is the process dying with vendor calls still open.
    _docker("kill", "app")
    check("steps were genuinely in flight when the process died",
          bool(in_flight), ", ".join(in_flight))
    _docker("start", "app")
    post_json(f"{mock_url}/_mock/latency", {"ms": 0})

    detail = wait_until_settled(url, run_id)
    stuck = [s["step_key"] for s in detail["steps"] if s["status"] in ("pending", "running")]
    check("every in-flight step was reclaimed after the restart", not stuck, str(stuck))
    check("run recovered to a healthy terminal state",
          detail["run"]["status"] == "succeeded", detail["run"]["status"])

    after = vendor_counts(mock_url)
    check("a second run for the same client created nothing new", before == after,
          f"{before} -> {after}")
    adopted = [
        s["step_key"] for s in detail["steps"]
        if (s.get("output") or {}).get("adopted")
    ]
    check("existing objects were found and adopted, not recreated",
          bool(adopted), f"{len(adopted)} step(s): {', '.join(adopted)}")


def phase_full_replay(url: str, mock_url: str, run_id: str) -> dict:
    heading("3. Operator replays the entire run from scratch")

    before = vendor_counts(mock_url)
    response = post_json(f"{url}/api/runs/{run_id}/replay?mode=all")
    print(f"  {DIM}reset {len(response.get('steps_reset', []))} step(s){RESET}")

    detail = wait_until_settled(url, run_id)
    after = vendor_counts(mock_url)

    check("replaying every step created nothing new", before == after,
          f"{before} -> {after}")
    check("run is healthy after replay", detail["run"]["status"] == "succeeded",
          detail["run"]["status"])

    short_circuited = [
        s["step_key"] for s in detail["steps"]
        if any("short_circuit" in (a.get("request") or {}) for a in s["attempts"])
    ]
    check("creates completed from the ledger without a vendor call",
          bool(short_circuited), f"{len(short_circuited)} step(s)")
    return detail


def phase_final_state(mock_url: str, detail: dict) -> None:
    heading("4. What the vendors actually hold")

    counts = vendor_counts(mock_url)
    steps = {s["step_key"]: s for s in detail["steps"]}

    expected_items = sum(
        1 for s in detail["steps"]
        if s["adapter"] == "monday" and s["action"] == "create_item"
        and s["status"] == "succeeded"
    )
    folder = steps.get("drive_folder", {}).get("output") or {}
    expected_folders = 1 + len(folder.get("subfolders") or {})

    check("exactly 1 Monday board", counts["monday_boards"] == 1, str(counts["monday_boards"]))
    check("exactly 1 Slack channel", counts["slack_channels"] == 1, str(counts["slack_channels"]))
    check(f"exactly {expected_folders} Drive folders",
          counts["drive_files"] == expected_folders, str(counts["drive_files"]))
    check(f"exactly {expected_items} Monday items (one per service bought)",
          counts["monday_items"] == expected_items, str(counts["monday_items"]))

    skipped = [s["step_key"] for s in detail["steps"] if s["status"] == "skipped"]
    print(f"  {DIM}{len(skipped)} step(s) deliberately skipped — services not purchased{RESET}")


# ----------------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--mock-url", default="http://localhost:8081")
    parser.add_argument("--secret", default="dev-secret-change-me")
    parser.add_argument("--no-restart", action="store_true",
                        help="skip the worker-restart case even if Docker is available")
    args = parser.parse_args()

    print(f"{BOLD}Proving idempotency against {args.url}{RESET}")
    post_json(f"{args.mock_url}/_mock/reset")

    can_restart = not args.no_restart and _docker_ready()

    detail = phase_dedupe_and_retry(args.url, args.mock_url, args.secret)
    run_id = detail["run"]["id"]

    phase_kill_worker(args.url, args.mock_url, args.secret, can_restart)
    detail = phase_full_replay(args.url, args.mock_url, run_id)
    phase_final_state(args.mock_url, detail)

    print()
    if _failures:
        print(f"{RED}{BOLD}{len(_failures)} check(s) failed:{RESET} " + "; ".join(_failures))
        return 1
    print(f"{GREEN}{BOLD}All checks passed.{RESET} Four routes to a duplicate, zero duplicates.")
    return 0


def _docker(*args: str) -> None:
    subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    result = subprocess.run(
        ["docker", "compose", "ps", "-q", "app"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


if __name__ == "__main__":
    sys.exit(main())
