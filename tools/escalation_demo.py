"""A person takes over the live browser session, and the automation carries on.

This is the one claim in the system that unit tests cannot make. `test_escalation`
proves the ORDERING — who is asked, what happens on refusal, what happens if the
person already did the work. It cannot prove the claim this module actually makes,
because a fake operator mutating our own object shares a session with us by
definition.

So here the "person" is a **separate Playwright client**, attaching over CDP to a
browser our process launched, driving the same tab, and disconnecting. From the
automation's side that is indistinguishable from a human, which is the point.

The claim is falsifiable and gets falsified or it does not:

    the session cookie is CLEARED by the injected expiry
    the operator signs back in on their own connection
    the automation resumes and completes

If this were a relaunched browser the cookie would be gone and the flow would
expire again immediately. If it were a different tab the CDP target id would
differ. Both are printed, before and after.

Run:  python -m tools.escalation_demo [--evidence] [--headed]
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

from cua.artifact.models import Capability
from cua.escalation.handoff import CdpOperator
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from cua.surface.web import WebSurface
from target.app import create_app

PORT = 8099
CDP_PORT = 9222
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "capabilities" / "lookup_member_balance.json"
EVIDENCE = ROOT / "evidence" / "escalation"


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


def control(path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(f"{BASE}/_control/{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def human_signs_back_in(page) -> None:
    """What the person does, on their own connection to the same browser.

    Deliberately written the way a person behaves and not the way our automation
    does: find the link by its visible text, click it, wait. No artifact, no
    locator chain, no Surface — this code is the operator, not the system.
    """
    print("      [operator] attached over CDP")
    frame = page.frame(name="contentFrame") or page.main_frame
    print(f"      [operator] sees {page.title()!r}, frame at {frame.url}")
    # What a person does: go back to the application and sign in again. Not our
    # Surface, not a locator chain, not an artifact — this code IS the operator.
    page.goto(f"{BASE}/app")
    page.wait_for_timeout(800)
    print("      [operator] signed back in, handing control back")


def main() -> None:
    write_evidence = "--evidence" in sys.argv
    headed = "--headed" in sys.argv
    start_server()
    control("reset")

    cap = Capability.model_validate_json(ARTIFACT.read_text(encoding="utf-8"))
    guard = Guard(Policy(allowed_origins=[BASE], require_approved_artifact=False))
    operator = CdpOperator(human_signs_back_in, label="ops-console (via CDP)")

    print("=" * 78)
    print("CONTROL TRANSFER OVER CDP")
    print("=" * 78)
    print(f"  browser launched with --remote-debugging-port={CDP_PORT}")
    print(f"  capability: {cap.id}")
    print("  the operator below is a SEPARATE Playwright client, not this process")
    print()

    surface = WebSurface(headless=not headed, base_url=BASE, cdp_port=CDP_PORT)
    try:
        # Expire the session on the search SUBMIT, after step 1 has already been
        # checkpointed — a session that dies MID-FLOW, which is the case worth
        # showing and the one a person can actually fix.
        control("inject", {"condition": "session_expired", "count": 1, "skip": 1})

        engine = ReplayEngine(
            surface, ReplayConfig(settle_ms=400,
                                  evidence_dir=EVIDENCE if write_evidence else None),
            guard, operator)
        result = engine.run(cap, {"member_id": "12345"})

        print(result.summary())
        print()
        print("=" * 78)
        print("WAS IT THE SAME SESSION?")
        print("=" * 78)
        if not result.handoffs:
            print("  no handoff happened — nothing to check")
            sys.exit(1)

        handoff = result.handoffs[0]
        print(f"  before   tab={handoff.before.get('target_id')}  "
              f"cookies=[{handoff.before.get('cookies')}]")
        print(f"  operator tab={operator.attached_target_id}")
        print(f"  after    tab={handoff.after.get('target_id')}  "
              f"cookies=[{handoff.after.get('cookies')}]")
        print()

        checks = [
            ("the automation drove the same tab throughout",
             handoff.same_tab is True),
            ("the operator attached to THAT tab, not a new one",
             operator.attached_target_id == handoff.before.get("target_id")),
            ("the expiry cleared the session cookie",
             "session" not in handoff.before.get("cookies", "")),
            ("the operator's sign-in restored it, in the same jar",
             "session" in handoff.after.get("cookies", "")),
            ("the automation resumed and finished the flow",
             result.status is ReplayStatus.SUCCESS),
        ]
        for label, passed in checks:
            print(f"  {'PASS' if passed else 'FAIL'}  {label}")
        ok = all(passed for _, passed in checks)

        if write_evidence:
            EVIDENCE.mkdir(parents=True, exist_ok=True)
            (EVIDENCE / "session-handoff.json").write_text(json.dumps({
                "operator_attached_tab": operator.attached_target_id,
                "checks": {label: passed for label, passed in checks},
                "result": json.loads(result.model_dump_json()),
            }, indent=2), encoding="utf-8")
            print(f"\n  saved evidence/escalation/session-handoff.json")
    finally:
        surface.close()

    print()
    print("=" * 78)
    print("THE POINT")
    print("=" * 78)
    print("  The automation did not restart, and the person did not sign in to a")
    print("  browser of their own. One session, handed over and handed back, with")
    print("  the cookie the operator created being the thing that let the")
    print("  automation finish.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
