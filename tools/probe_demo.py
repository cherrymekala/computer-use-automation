"""Discover what can go wrong, then put it in the artifact.

The gap this closes: a happy-path discovery records no error handling, because
nothing went wrong. RPA has the same gap and fills it by hand.

Here the flow is replayed deliberately broken, once per scenario, and the model is
asked one narrow question about the screen it lands on: what KIND of thing is
this? Two kinds of scenario, and the difference matters:

  INJECTED     needs a hook into the app (`/_control/inject`). Ours has one, which
               is the first reason D3 built an app rather than using a demo site.
  DATA-DRIVEN  just different inputs — 99999 does not exist, 22222 has no savings
               account. **Needs no hook at all**, so this half works against an
               application nobody controls.

Every rule it proposes lands in a DRAFT artifact for a human to approve. The
marker each rule keys on is chosen by CODE, not the model: text seen on the broken
screen and on no screen of a successful run.

Run:  python -m tools.probe_demo --real [--write] [--evidence]
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

from cua.artifact.models import Capability
from cua.discovery.probe import OutcomeProber, Scenario
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from cua.surface.web import WebSurface
from target.app import create_app
from tools.discovery_demo import load_env

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parents[1]
#: The artifact the REAL discovery run produced — which has no outcome rules at
#: all, because the happy path never met an error. That is the gap being closed,
#: and probing the hand-written artifact instead would measure nothing: it already
#: contains the answers.
ARTIFACT = ROOT / "evidence" / "discovery" / "real-run-capability.json"
EVIDENCE = ROOT / "evidence" / "probe"


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


def control(path: str, payload: dict | None = None) -> None:
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(f"{BASE}/_control/{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5):
        pass


def inject(condition: str, skip: int = 1):
    def arrange() -> None:
        control("reset")
        control("inject", {"condition": condition, "count": 1, "skip": skip})
    return arrange


def scenarios() -> list[Scenario]:
    return [
        # Data-driven: no hook needed. This half generalises to any application.
        Scenario("member does not exist", lambda: control("reset"),
                 inputs={"member_id": "99999"}),
        Scenario("member has no savings account", lambda: control("reset"),
                 inputs={"member_id": "22222"}),
        Scenario("record is access-restricted", lambda: control("reset"),
                 inputs={"member_id": "33333"}),
        # Injected: needs the control endpoint.
        Scenario("session expires mid-flow", inject("session_expired")),
        Scenario("application error", inject("app_error")),
        Scenario("maintenance interstitial", inject("interstitial", skip=0)),
    ]


def main() -> None:
    if "--real" not in sys.argv:
        print("This one needs a model — it asks Claude to classify each screen.\n"
              "  python -m tools.probe_demo --real [--write] [--evidence]")
        sys.exit(2)
    load_env()
    from cua.discovery.clients import AnthropicClient

    start_server()
    cap = Capability.model_validate_json(ARTIFACT.read_text(encoding="utf-8"))
    guard = Guard(Policy(allowed_origins=[BASE], require_approved_artifact=False))
    model = AnthropicClient()

    print("=" * 78)
    print("ADVERSARIAL OUTCOME DISCOVERY")
    print("=" * 78)
    print(f"  capability   {cap.id}")
    print(f"  starts with  {len(cap.outcomes) + sum(len(s.outcomes) for s in cap.steps)}"
          f" outcome rule(s)")
    print(f"  model        {model.surface_of_origin}")
    print()

    surface = WebSurface(headless=True, base_url=BASE)
    try:
        report = OutcomeProber(surface, model, guard,
                               ReplayConfig(settle_ms=350)).probe(
            cap, {"member_id": "12345"}, scenarios())
        print(report.summary())
    finally:
        surface.close()

    if not report.rules:
        print("\n  nothing proposed")
        sys.exit(1)

    # The proposals go on the CAPABILITY, not on a step: none of them belong to
    # one particular step, which is exactly what capability-level outcomes are for.
    proposed = cap.model_copy(update={"outcomes": [*cap.outcomes, *report.rules]})
    print()
    print("=" * 78)
    print("THE ARTIFACT, WITH WHAT THE PROBE FOUND")
    print("=" * 78)
    print(proposed.summary())
    print(f"  cost         {model.cost_note()}")
    print()
    print("  Status is still DRAFT. Every rule above is a PROPOSAL for a human to")
    print("  approve — a model that could promote its own hard failures to")
    print("  business outcomes would report success while broken.")

    # Do the proposed rules actually fire? A rule nobody has seen work is a guess.
    print()
    print("=" * 78)
    print("DO THEY FIRE?  (replaying each scenario against the enriched artifact)")
    print("=" * 78)
    verified = 0
    surface = WebSurface(headless=True, base_url=BASE)
    try:
        engine = ReplayEngine(surface, ReplayConfig(settle_ms=350), guard)
        for scenario in scenarios():
            scenario.arrange()
            result = engine.run(proposed, scenario.inputs or {"member_id": "12345"})
            classified = result.outcome_code is not None
            verified += classified
            print(f"  {'CLASSIFIED' if classified else 'unclassified'}  "
                  f"{scenario.name:<30} {result.status.value:<17} "
                  f"{result.outcome_code or '-'}")
    finally:
        surface.close()

    if "--write" in sys.argv:
        out = ROOT / "capabilities" / "lookup_member_balance.discovered.json"
        out.write_text(proposed.model_dump_json(indent=2), encoding="utf-8")
        print(f"\n  wrote {out.relative_to(ROOT)}")
    if "--evidence" in sys.argv:
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "outcome-probe.txt").write_text(report.summary(), encoding="utf-8")
        (EVIDENCE / "enriched-capability.json").write_text(
            proposed.model_dump_json(indent=2), encoding="utf-8")
        print(f"  saved evidence/probe/")

    print()
    print("=" * 78)
    print("THE POINT")
    print("=" * 78)
    print(f"  The happy-path recording classified 0 of {len(scenarios())} error")
    print(f"  paths. After one adversarial pass it classifies {verified}.")
    print("  Half the scenarios needed no hook into the app at all.")
    sys.exit(0 if verified else 1)


if __name__ == "__main__":
    main()
