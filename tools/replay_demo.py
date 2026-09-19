"""Replay one artifact against the real app, eight ways. No model anywhere.

tests/test_replay_engine.py proves the engine's ORDERING against scripted screens.
This proves the same artifact survives contact with the actual hostile app — the
iframe, the unnamed input, the ids that change on every render, the grid with no
semantics. Both are needed: the unit tests can reach cases a live app cannot, and
a live app can break assumptions no fake would.

Every run below executes the SAME committed capability file. Nothing is special
cased; the only thing that differs is the input, or a system condition injected
into the app out of band.

Run:  python -m tools.replay_demo            # print results
      python -m tools.replay_demo --evidence # ...and write /evidence/replay
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

from cua.artifact.models import Capability
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from cua.surface.web import WebSurface
from target.app import create_app

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "capabilities" / "lookup_member_balance.json"
EVIDENCE = ROOT / "evidence" / "replay"


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


def control(path: str, payload: dict | None = None) -> dict:
    """Drive the app's injection endpoint.

    Out of band on purpose — see the note in target/app.py. If the condition were
    a URL parameter it would end up baked into the recorded artifact, and
    "replay this capability against a server that is about to fall over" would
    mean editing the artifact first.
    """
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(f"{BASE}/_control/{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------
# The scenarios. Each is (label, inputs, injection, what we expect and why).
# ---------------------------------------------------------------------------

SCENARIOS: list[tuple[str, dict, dict | None, ReplayStatus, str | None, str]] = [
    ("happy path", {"member_id": "12345"}, None,
     ReplayStatus.SUCCESS, None,
     "The balance is read by anchor, not by selector or by hard-coded value."),

    ("record not found", {"member_id": "99999"}, None,
     ReplayStatus.BUSINESS_OUTCOME, "MEMBER_NOT_FOUND",
     "An ANSWER, not a failure. The screen also fails the step's checkpoint — "
     "outcomes are checked first, which is the whole point."),

    ("member with no savings account", {"member_id": "22222"}, None,
     ReplayStatus.BUSINESS_OUTCOME, "NO_SAVINGS_ACCOUNT",
     "Detected by TEXT_ABSENT on the last step. The flow succeeded; the thing "
     "asked for does not exist."),

    ("restricted record", {"member_id": "33333"}, None,
     ReplayStatus.BUSINESS_OUTCOME, "ACCESS_RESTRICTED",
     "Permission denial, classified as a business outcome because the caller "
     "needs to know. A different institution could classify it differently by "
     "editing the artifact, not the engine."),

    ("malformed input", {"member_id": "abc"}, None,
     ReplayStatus.REJECTED, None,
     "Refused by the declared pattern before the browser was touched. Note this "
     "makes the app's OWN validation error unreachable — a good problem."),

    ("session expires mid-flow", {"member_id": "12345"},
     {"condition": "session_expired", "count": 1, "skip": 1},
     ReplayStatus.NEEDS_HUMAN, "SESSION_EXPIRED",
     "Fires on the submit, after step 1 had already been checkpointed. Declared "
     "once at the capability level because it can happen on any step."),

    ("maintenance interstitial", {"member_id": "12345"},
     {"condition": "interstitial", "count": 1},
     ReplayStatus.SUCCESS, None,
     "A modal covers the page AFTER the search commits. Dismissed and carried "
     "on — and critically, the search is NOT resubmitted."),

    ("application error", {"member_id": "12345"},
     {"condition": "app_error", "count": 1, "skip": 1},
     ReplayStatus.FAILED, "APP_ERROR",
     "Nobody can fix this in-session, so it fails with evidence rather than "
     "escalating to a person who would be able to do nothing."),
]


def main() -> None:
    write_evidence = "--evidence" in sys.argv
    start_server()

    cap = Capability.model_validate_json(ARTIFACT.read_text(encoding="utf-8"))
    print(f"artifact  {ARTIFACT.relative_to(ROOT)}  ({ARTIFACT.stat().st_size:,} bytes)")
    print(cap.summary())
    print()

    # The policy is stated here rather than defaulted, because the engine fails
    # closed: with no guard, nothing runs. `require_approved_artifact=False`
    # because this artifact is still DRAFT — that is the human-attended setting,
    # and tools/safety_demo.py shows what the unattended default does with it.
    guard = Guard(Policy(allowed_origins=[BASE], require_approved_artifact=False))
    print(f"policy    origins={guard.policy.allowed_origins}  "
          f"irreversible={guard.policy.irreversible.value}  "
          f"approved-only={guard.policy.require_approved_artifact}\n")

    surface = WebSurface(headless=True, base_url=BASE)
    engine = ReplayEngine(surface, ReplayConfig(
        settle_ms=350, evidence_dir=EVIDENCE if write_evidence else None), guard)
    failures = 0

    try:
        for label, inputs, injection, want_status, want_code, why in SCENARIOS:
            control("reset")
            if injection:
                control("inject", injection)

            result = engine.run(cap, inputs)
            agreed = result.status is want_status and result.outcome_code == want_code
            failures += 0 if agreed else 1

            print("=" * 78)
            print(f"{label.upper()}   {'as expected' if agreed else '*** UNEXPECTED ***'}")
            print("=" * 78)
            print(f"  why this matters: {why}")
            print(result.summary())
            if write_evidence:
                path = EVIDENCE / f"{label.replace(' ', '-')}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
                print(f"  saved    {path.relative_to(ROOT)}")
            print()
    finally:
        surface.close()

    print("=" * 78)
    print("THE POINT")
    print("=" * 78)
    print("  One artifact. Eight runs. Five distinct statuses, four outcome codes,")
    print("  one recovery — and zero model calls, which is asserted in the result")
    print("  of every run and enforced by tests/test_replay_has_no_model.py.")
    if failures:
        print(f"\n  {failures} scenario(s) did not match expectations.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
