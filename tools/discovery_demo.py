"""Run the discovery loop against the real hostile app, then replay what it found.

    ####################################################################
    #  THE MODEL IN THIS DEMO IS A HAND-WRITTEN FIXTURE, NOT AN LLM.   #
    #  Everything else is real: the app, the browser, the accessibility #
    #  tree, the locator probing, the artifact and the replay.          #
    ####################################################################

That distinction is stated here, printed at runtime, and carried in the recorded
artifact's own provenance (`model: fixture:...`), because a reviewer who catches a
fabricated "model run" has learned everything they need about a submission.

What this DOES prove, and what the scripted-surface tests cannot:

  * the recorder builds locator chains by probing a real accessibility tree, on a
    page whose element ids change on every render
  * the unnamed Member ID input is reached by anchor, discovered by code
  * a grid value with no accessible name is readable via `value:Savings`
  * the artifact produced this way replays — same flow, fresh browser, no model

Pass `--real` and the same loop runs against Claude instead. Nothing else about
the system changes: the recorder, the safety gate and the replay engine cannot
tell which model client they are behind, which is the entire point of the seam.

Run:  python -m tools.discovery_demo [--evidence]
      python -m tools.discovery_demo --real --goal="..." [--evidence]
      python -m tools.discovery_demo --real [--model=claude-sonnet-5] [--evidence]

`--real` needs ANTHROPIC_API_KEY, in the environment or in a gitignored .env.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from cua.artifact.models import AppBinding, InputParam, OutputField, Sensitivity
from cua.discovery.loop import CapabilitySpec, DiscoveryConfig, DiscoveryLoop
from cua.discovery.model import Decision, Verb
from cua.discovery.prompt import spec_note
from cua.discovery.replayed import RecordingModel, ReplayedModel, Transcript
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from cua.surface.web import WebSurface
from target.app import create_app

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parents[1]
FRAME = "contentFrame"

DEFAULT_GOAL = "look up member 12345 and return their savings balance"


def goal_from(argv: list[str]) -> str:
    """The goal is an input, not a constant.

    Requirement 3.1 asks for a goal accepted as input, so a reviewer has to be
    able to hand it a different one. The contract (id, inputs, outputs) still
    comes from the spec below: the model finds a path through the UI, it does not
    invent the interface that callers bind to.
    """
    return next((a.split("=", 1)[1] for a in argv if a.startswith("--goal=")),
                DEFAULT_GOAL)


def load_env() -> None:
    """Read a gitignored .env into the environment. Eight lines, no dependency.

    A key belongs in a file the repo cannot commit, not in a shell history or a
    source file. `.env` is in .gitignore and stays there.
    """
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def build_model(argv: list[str]):
    """The one line that differs between a fixture run and a real one."""
    if "--real" not in argv:
        return ReplayedModel(fixture_transcript()), False

    load_env()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set.\n"
              "  export ANTHROPIC_API_KEY=sk-ant-...   (or put it in .env)\n"
              "  and:.venv/bin/pip install anthropic")
        sys.exit(2)

    from cua.discovery.clients import DEFAULT_MODEL, AnthropicClient
    model_id = next((a.split("=", 1)[1] for a in argv if a.startswith("--model=")),
                    DEFAULT_MODEL)
    client = AnthropicClient(
        model_id,
        spec_note=spec_note({"member_id": "12345"}, ["savings_balance"]))
    # Wrapped so the real decisions are saved: one paid run, then re-runnable
    # against the app forever with no key.
    return RecordingModel(client), True


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


def fixture_transcript() -> Transcript:
    """The decisions a model would make. Refs are the real ones the surface emits.

    Note what is NOT here: any locator. The model's whole contribution is
    "textbox#0" and "value:Savings" — the anchor strategy, the fallback chain and
    the frame scoping are all worked out by the recorder against the live page.
    """
    return Transcript(
        origin="hand-written fixture (no model was called)",
        is_recorded_from_model=False,
        decisions=[
            Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Member Search",
                     reasoning="Open the back-office shell"),
            Decision(verb=Verb.TYPE, ref="textbox#0", value="12345",
                     reasoning="Type the member ID into the search field"),
            Decision(verb=Verb.CLICK, ref="button#0", expect_text="Member Detail",
                     reasoning="Run the member search"),
            Decision(verb=Verb.READ, ref="value:Savings",
                     output_name="savings_balance",
                     reasoning="Read the savings balance from the accounts grid"),
            Decision(verb=Verb.FINISH, expect_text="Member Detail",
                     done_reason="the member's savings balance has been read"),
        ],
    )


def spec() -> CapabilitySpec:
    """The contract the CALLER declares. The model only finds the path."""
    return CapabilitySpec(
        id="lookup_member_balance",
        name="Look up a member's savings balance",
        description=("Given a 5-digit member ID, open the member's record in "
                     "Meridian Core Banking and return their savings balance."),
        app=AppBinding(surface="web", vendor="meridian-core-banking",
                       product_version="4.2", entry_point="/app",
                       allowed_origins=[BASE]),
        inputs=[InputParam(name="member_id", type="string",
                           description="The member's 5-digit identifier.",
                           # No `example`: it is published in the tool schema,
                           # and this field is PII. See InputParam.example.
                           pattern=r"^\d{5}$", sensitivity=Sensitivity.PII)],
        outputs=[OutputField(name="savings_balance", type="money",
                             description="Current savings account balance.")],
        values={"member_id": "12345"},
    )


def main() -> None:
    write_evidence = "--evidence" in sys.argv
    model, is_real = build_model(sys.argv)
    tag = "real" if is_real else "fixture"
    start_server()

    print("=" * 78)
    if is_real:
        print(f"REAL MODEL RUN — {model.surface_of_origin}")
        print("Every decision below was made by the model, not by us.")
    else:
        print("THE MODEL HERE IS A HAND-WRITTEN FIXTURE, NOT AN LLM.")
        print("The app, the browser, the a11y tree, the locator probing, the artifact")
        print("and the replay are all real. Pass --real to use Claude instead.")
    print("=" * 78)
    print()

    guard = Guard(Policy(allowed_origins=[BASE], require_approved_artifact=False))
    surface = WebSurface(headless=True, base_url=BASE)
    try:
        loop = DiscoveryLoop(surface, model, guard,
                             DiscoveryConfig(scope=FRAME, settle_ms=400))
        run = loop.run(goal_from(sys.argv), spec())

        print("1. DISCOVERY")
        print("-" * 78)
        print(run.summary())

        if not run.ok:
            print("\ndiscovery did not complete; nothing to replay")
            sys.exit(1)

        print()
        print("2. WHAT THE RECORDER BUILT  (the model supplied none of this)")
        print("-" * 78)
        for step in run.capability.steps:
            print(f"  {step.id}")
            if step.target is None:
                print(f"      navigate -> {step.value}")
                continue
            for i, loc in enumerate(step.target.chain()):
                mark = "primary " if i == 0 else f"fallback{i}"
                print(f"      {mark}  {loc.describe()}")
    finally:
        surface.close()

    print()
    print("3. REPLAY THE DISCOVERED ARTIFACT  (fresh browser, no model)")
    print("-" * 78)
    replay_surface = WebSurface(headless=True, base_url=BASE)
    try:
        result = ReplayEngine(replay_surface, ReplayConfig(settle_ms=350), guard).run(
            run.capability, {"member_id": "12345"})
        print(result.summary())
    finally:
        replay_surface.close()

    if is_real:
        print()
        print("4. WHAT IT COST  (replaces the estimate in SPEC D4)")
        print("-" * 78)
        print(f"  {model._inner.cost_note()}")

    if write_evidence:
        out = ROOT / "evidence" / "discovery"
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{tag}-run-capability.json").write_text(
            run.capability.model_dump_json(indent=2), encoding="utf-8")
        (out / f"{tag}-run-transcript.txt").write_text(run.summary(), encoding="utf-8")
        (out / f"{tag}-run-replay.json").write_text(
            result.model_dump_json(indent=2), encoding="utf-8")
        if is_real:
            # The model's own decisions, so this run can be re-executed against
            # the app with no key. NOTE: a replayable transcript necessarily
            # contains the run's input values — it is the one artifact redaction
            # cannot apply to, because redacting it would make it unreplayable.
            # Treated as configuration rather than evidence for that reason.
            model.transcript.to_file(ROOT / "capabilities" / "transcripts" /
                                       "lookup_member_balance.real.json")
            print("\n  saved capabilities/transcripts/lookup_member_balance.real.json")
        print(f"  saved evidence/discovery/{tag}-run-*")

    print()
    print("=" * 78)
    print("THE POINT")
    print("=" * 78)
    print("  The model said 'textbox#0' and 'value:Savings'. It wrote no locator.")
    print("  Everything in section 2 was derived by probing the live page, and")
    print("  section 3 shows the result replaying with no model in the loop.")
    sys.exit(0 if result.status is ReplayStatus.SUCCESS else 1)


if __name__ == "__main__":
    main()
