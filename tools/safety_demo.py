"""The guardrails against the real app, using the capability that actually writes.

tests/test_safety.py proves each control in isolation. This shows the one thing a
unit test cannot: the same artifact, the same inputs, six different policies —
and a real account either gets opened or does not.

The run to watch is the second one. Six steps execute, the seventh stops and asks,
and the member ends with exactly the accounts they started with — verified by
asking the app over HTTP, not by trusting our own result object. That is the
argument for classifying risk per step rather than per capability: a gate around
the whole run could only approve or refuse all eight, so it gets configured to
approve and stops being a control.

Run:  python -m tools.safety_demo
      python -m tools.safety_demo --interactive   # approve at the console
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

from cua.artifact.models import Capability, Status
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.approval import ConsoleApprover, DenyAll, PreApproved
from cua.safety.policy import Guard, IrreversibleRule, Policy
from cua.surface.web import WebSurface
from target.app import create_app

PORT = 8099   # must match the artifact's allowed_origins, or the allowlist stops
              # every run before it starts — which is how this was first noticed
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "capabilities" / "open_savings_subaccount.json"
EVIDENCE = ROOT / "evidence" / "safety"

INPUTS = {"member_id": "12345", "opening_deposit": "500.00"}

#: The exact thing a reviewer signs off. Version and step are both part of it, so
#: re-recording the capability invalidates the approval by construction.
SCOPE = "open_savings_subaccount@1.0.0#create_account"


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


def accounts_for(member_id: str) -> int:
    """Count the member's accounts by asking the APP, over HTTP.

    The claim being demonstrated is "nothing was created". Reading that off our
    own result object would be circular, and importing the app's data structures
    directly would still be us marking our own homework. The server is the only
    witness that counts.
    """
    with urllib.request.urlopen(f"{BASE}/_control/accounts/{member_id}", timeout=5) as r:
        return len(json.loads(r.read())["accounts"])


def reset() -> None:
    req = urllib.request.Request(f"{BASE}/_control/reset", data=b"{}",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5):
        pass


def scenarios(interactive: bool):
    """(label, policy, approver, expected status, why this is the interesting bit)."""
    return [
        ("unattended, DRAFT artifact",
         Policy(allowed_origins=[BASE]), DenyAll(),
         ReplayStatus.BLOCKED,
         "Stopped before the browser opened. A DRAFT is a flow a model wrote and "
         "nobody reviewed — 'a model wrote an automation and it ran against "
         "production' is not a sentence that survives an audit."),

        ("attended, but nobody approves",
         Policy(allowed_origins=[BASE], require_approved_artifact=False), DenyAll(),
         ReplayStatus.BLOCKED,
         "THE ONE TO WATCH. Six steps ran; the seventh stopped and asked. The "
         "form is filled in and waiting, no account was created, and the step "
         "record says GATE rather than FAIL — it was never attempted."),

        ("policy forbids writes outright",
         Policy(allowed_origins=[BASE], require_approved_artifact=False,
                irreversible=IrreversibleRule.DENY), PreApproved({SCOPE}),
         ReplayStatus.BLOCKED,
         "The approver would have said yes. The policy never asks it — a "
         "read-only job stays read-only however it is invoked."),

        ("approved in a change ticket",
         Policy(allowed_origins=[BASE], require_approved_artifact=False),
         ConsoleApprover() if interactive else PreApproved({SCOPE}, approver="jo@bank"),
         ReplayStatus.SUCCESS,
         "The same artifact, the same inputs, one scoped approval — and now an "
         "account really is opened."),

        ("a stale approval after a re-record",
         Policy(allowed_origins=[BASE], require_approved_artifact=False),
         PreApproved({"open_savings_subaccount@0.9.0#create_account"}),
         ReplayStatus.BLOCKED,
         "An approval issued against an older version does not carry forward. "
         "Re-recording the flow invalidates it by construction."),

        ("the deployment does not allow this host",
         Policy(allowed_origins=["https://meridian.example.com"],
                require_approved_artifact=False), PreApproved({SCOPE}),
         ReplayStatus.BLOCKED,
         "The capability asks for an origin the deployment never granted. A "
         "capability can narrow its own reach and can never widen it."),
    ]


def main() -> None:
    interactive = "--interactive" in sys.argv
    start_server()

    cap = Capability.model_validate_json(ARTIFACT.read_text(encoding="utf-8"))
    print(cap.summary())
    print(f"  status   {cap.status.value.upper()}  "
          f"(requires_approval={cap.tool_schema()['requires_approval']})")
    print(f"  approval scope for the irreversible step: {SCOPE}\n")

    surface = WebSurface(headless=True, base_url=BASE)
    failures = 0
    try:
        for label, policy, approver, want, why in scenarios(interactive):
            reset()
            before = accounts_for(INPUTS["member_id"])
            engine = ReplayEngine(
                surface, ReplayConfig(settle_ms=300, evidence_dir=EVIDENCE),
                Guard(policy, approver))
            result = engine.run(cap, INPUTS)
            after = accounts_for(INPUTS["member_id"])

            agreed = result.status is want
            failures += 0 if agreed else 1
            print("=" * 78)
            print(f"{label.upper()}   {'as expected' if agreed else '*** UNEXPECTED ***'}")
            print("=" * 78)
            print(f"  policy   approved-only={policy.require_approved_artifact}  "
                  f"irreversible={policy.irreversible.value}  "
                  f"origins={policy.allowed_origins}")
            print(f"  why      {why}")
            print(result.summary())
            print(f"  accounts on file for the member: {before} -> {after}"
                  f"{'   (nothing was created)' if before == after else '   CREATED'}")
            path = EVIDENCE / f"{label.replace(' ', '-').replace(',', '')}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "policy": policy.model_dump(mode="json"),
                "approver": type(approver).__name__,
                "accounts_before": before,
                "accounts_after": after,
                "result": json.loads(result.model_dump_json()),
            }, indent=2), encoding="utf-8")
            print(f"  saved    {path.relative_to(ROOT)}")
            print()
    finally:
        surface.close()

    print("=" * 78)
    print("THE POINT")
    print("=" * 78)
    print("  One artifact, one set of inputs, six policies, six different answers.")
    print("  Nothing about the capability changed between them — which is what it")
    print("  means for the guardrails to be a deployment concern rather than")
    print("  something the model that wrote the artifact gets to decide.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
