"""What the discovery loop must get right.

The division under test is the one from the model decides *what*, the
code decides *how it is written down*. So most of these tests feed the loop a
deliberately imperfect model and check that the artifact is still sound — a bad
ref, a checkpoint that is not true, a control with no durable locator, a risk
claim that is wrong. Those are the branches a real model rarely takes, which is
exactly why a transcript-driven fake is worth having.

The last test is the one that matters most: discover a capability, then replay it.
"""
from __future__ import annotations

from decimal import Decimal

from cua.artifact.models import (
    AppBinding,
    InputParam,
    OutputField,
    RiskClass,
    Sensitivity,
    Status,
)
from cua.discovery.loop import CapabilitySpec, DiscoveryConfig, DiscoveryLoop
from cua.discovery.model import Decision, Verb
from cua.discovery.recorder import Recorder, escalate_risk
from cua.discovery.replayed import ReplayedModel, Transcript
from cua.intervention import InterventionKind
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.approval import PreApproved
from cua.safety.policy import Guard, Policy
from cua.surface.types import Locator, Strategy, Target
from tests.fakes import Control, ScriptedSurface, screen

ORIGIN = "http://127.0.0.1:8099"
FAST = DiscoveryConfig(settle_ms=0)

SEARCH = screen(
    "search", "Member Search", "Meridian Core Banking",
    controls=(
        Control(role="textbox", anchor="Member ID", css="[name='ctl00$txtMemberId']"),
        Control(role="textbox", name="Branch code", labelled=True),
        Control(role="button", name="Search Member"),
    ),
    location=f"{ORIGIN}/app",
)
DETAIL = screen(
    "detail", "Member Detail", "Dana Whitfield", "Savings",
    controls=(Control(role="cell", anchor="Savings", value="4,812.55"),),
    location=f"{ORIGIN}/members/12345",
)


def spec(*, outputs: list[OutputField] | None = None) -> CapabilitySpec:
    return CapabilitySpec(
        id="lookup_member_balance",
        name="Look up a member's savings balance",
        description="Return a member's savings balance.",
        app=AppBinding(surface="web", vendor="meridian-core-banking",
                       product_version="4.2", entry_point="/app",
                       allowed_origins=[ORIGIN]),
        inputs=[InputParam(name="member_id", type="string", description="5-digit id",
                           pattern=r"^\d{5}$", sensitivity=Sensitivity.PII)],
        outputs=[OutputField(name="savings_balance", type="money",
                             description="Savings balance.")]
        if outputs is None else outputs,
        values={"member_id": "12345"},
    )


def good_transcript(**overrides) -> Transcript:
    decisions = [
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Member Search",
                 reasoning="Open the back-office shell"),
        Decision(verb=Verb.TYPE, ref="textbox#0", value="12345",
                 reasoning="Type the member ID into the search field"),
        Decision(verb=Verb.CLICK, ref="button#2", expect_text="Member Detail",
                 reasoning="Run the member search"),
        Decision(verb=Verb.READ, ref="cell#0", output_name="savings_balance",
                 reasoning="Read the savings balance"),
        Decision(verb=Verb.FINISH, expect_text="Member Detail",
                 done_reason="the balance has been read"),
    ]
    decisions = overrides.get("decisions", decisions)
    return Transcript(decisions=decisions, origin="hand-written fixture")


def guard() -> Guard:
    return Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False))


def discover(transcript: Transcript, screens=None, g: Guard | None = None,
             config: DiscoveryConfig | None = None,
             using: CapabilitySpec | None = None):
    surface = ScriptedSurface(screens or [SEARCH, SEARCH, DETAIL])
    loop = DiscoveryLoop(surface, ReplayedModel(transcript), g or guard(),
                         config or FAST)
    return surface, loop.run("look up member 12345's savings balance",
                             using or spec())


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------

def test_discovery_produces_a_valid_capability():
    _, run = discover(good_transcript())

    assert run.ok, run.error
    cap = run.capability
    assert [s.id for s in cap.steps] == ["navigate_1", "type_2", "click_3", "read_4"]
    # The goal is free text a human typed, so it is redacted like anything else.
    assert cap.provenance.goal == "look up member <member_id>'s savings balance"
    assert cap.provenance.steps_explored == 5


def test_a_discovered_capability_is_always_a_draft():
    """A model wrote it and nobody has read it yet. `Status.APPROVED` is a
    statement about human review, so discovery must not be able to produce it."""
    _, run = discover(good_transcript())
    assert run.capability.status is Status.DRAFT


def test_the_model_never_writes_a_locator():
    """. The transcript contains only refs; the chain is built by code.

    The Member ID field has no accessible name, so the only strategy that reaches
    it is the anchor — and the model contributed nothing to discovering that.
    """
    _, run = discover(good_transcript())
    typed = next(s for s in run.capability.steps if s.id == "type_2")

    strategies = [loc.strategy for loc in typed.target.chain()]
    assert Strategy.ANCHOR_RELATIVE in strategies
    assert typed.target.primary.strategy is Strategy.ANCHOR_RELATIVE
    # A fallback chain, not a single guess.
    assert len(typed.target.fallbacks) >= 1


def test_the_recorded_value_is_parameterised_not_hard_coded():
    """Otherwise the artifact is a macro that can only ever look up one member."""
    _, run = discover(good_transcript())
    typed = next(s for s in run.capability.steps if s.id == "type_2")
    assert typed.value == "${inputs.member_id}"
    assert "12345" not in run.capability.model_dump_json()


def test_the_extraction_transform_comes_from_the_declared_contract():
    """Declared `money`, so it must extract as money — not as trimmed text."""
    _, run = discover(good_transcript())
    read = next(s for s in run.capability.steps if s.id == "read_4")
    assert read.extract.output == "savings_balance"
    assert read.extract.transform == "money"


# ---------------------------------------------------------------------------
# The recorder's verification — , §D14
# ---------------------------------------------------------------------------

def test_a_locator_that_resolves_to_the_wrong_control_is_rejected():
    """`resolve()` says 'exactly one match'. That is not enough to write it down.

    Here two controls share the anchor 'Member ID', so the anchor candidate is
    ambiguous and must not survive — recording it would produce an artifact that
    replays cleanly and types into the wrong box.
    """
    ambiguous = screen(
        "ambiguous", "Member Search",
        controls=(Control(role="textbox", anchor="Member ID"),
                  Control(role="textbox", anchor="Member ID"),
                  Control(role="button", name="Search Member")),
        location=f"{ORIGIN}/app",
    )
    surface = ScriptedSurface([ambiguous])
    recorder = Recorder(surface=surface)
    element = surface.observe().elements[0]

    assert recorder.build_target(element, "main") is None


def test_every_recorded_fallback_was_actually_probed():
    """A chain of plausible-looking locators nobody executed is why self-healing
    locators disappoint. Each one here resolved, at record time, to this control."""
    surface = ScriptedSurface([SEARCH])
    recorder = Recorder(surface=surface)
    element = next(e for e in surface.observe().elements if e.ref == "button#2")

    target = recorder.build_target(element, "main")
    for locator in target.chain():
        probe = Target(scope="main", primary=locator)
        assert surface.resolve(probe) is not None
        assert surface.identify(probe) == "button#2"


def test_a_checkpoint_that_is_not_true_is_not_recorded():
    """. The cheapest moment to catch a false checkpoint is while the
    page is still on screen."""
    wrong = good_transcript().decisions
    wrong[2] = Decision(verb=Verb.CLICK, ref="button#2",
                        expect_text="Account Opened Successfully",
                        reasoning="Run the member search")
    _, run = discover(good_transcript(decisions=wrong))

    clicked = next(s for s in run.capability.steps if s.id == "click_3")
    assert clicked.checkpoint is None
    note = next(e.note for e in run.transcript if e.n == 3)
    assert "was not present" in note


def test_a_control_with_no_durable_locator_is_reported_not_recorded():
    bare = screen("bare", "Member Search",
                  controls=(Control(role="textbox"),),   # no name, anchor or css
                  location=f"{ORIGIN}/app")
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Member Search",
                 reasoning="open"),
        Decision(verb=Verb.TYPE, ref="textbox#0", value="12345", reasoning="type"),
        Decision(verb=Verb.FINISH, expect_text="Member Search", done_reason="done"),
    ])
    _, run = discover(transcript, screens=[bare, bare, bare])

    assert not run.ok
    assert "no durable locator" in next(e.note for e in run.transcript if e.n == 2)


# ---------------------------------------------------------------------------
# Risk — 
# ---------------------------------------------------------------------------

def test_the_system_raises_a_risk_the_model_understated():
    surface = ScriptedSurface([screen("f", controls=(
        Control(role="button", name="Create Account"),))])
    element = surface.observe().elements[0]

    risk, note = escalate_risk(RiskClass.SAFE, element)
    assert risk is RiskClass.IRREVERSIBLE
    assert "create" in note


def test_the_system_never_lowers_a_risk_the_model_raised():
    """One-directional by construction. A model that is cautious stays cautious."""
    surface = ScriptedSurface([screen("f", controls=(Control(role="button", name="Back"),))])
    element = surface.observe().elements[0]
    assert escalate_risk(RiskClass.IRREVERSIBLE, element)[0] is RiskClass.IRREVERSIBLE


def test_an_understated_irreversible_action_is_still_gated():
    """The whole point of D15: a model saying 'safe' about an Open Account button
    must not walk straight through the control built to stop exactly that."""
    form = screen("form", "Open Sub-Account",
                  controls=(Control(role="button", name="Create Account"),),
                  location=f"{ORIGIN}/app")
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Open Sub-Account",
                 reasoning="open the form"),
        Decision(verb=Verb.CLICK, ref="button#0", risk=RiskClass.SAFE,
                 reasoning="just a harmless button"),
    ])
    surface, run = discover(transcript, screens=[form, form, form])

    assert not run.ok
    assert run.intervention.kind is InterventionKind.APPROVAL
    # Nothing was clicked.
    assert [a.kind.value for a in surface.acted] == ["navigate"]


def test_with_an_approval_the_irreversible_step_is_recorded():
    form = screen("form", "Open Sub-Account",
                  controls=(Control(role="button", name="Create Account"),),
                  location=f"{ORIGIN}/app")
    done = screen("done", "Sub-Account Created", location=f"{ORIGIN}/app")
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Open Sub-Account",
                 reasoning="open the form"),
        Decision(verb=Verb.CLICK, ref="button#0", expect_text="Sub-Account Created",
                 risk=RiskClass.IRREVERSIBLE, reasoning="submit the form"),
        Decision(verb=Verb.FINISH, expect_text="Sub-Account Created", done_reason="done"),
    ])
    approving = Guard(
        Policy(allowed_origins=[ORIGIN], require_approved_artifact=False),
        PreApproved({"lookup_member_balance@discovery#step_2"}))
    _, run = discover(transcript, screens=[form, form, done, done], g=approving,
                      using=spec(outputs=[]))

    assert run.ok, run.error
    recorded = next(s for s in run.capability.steps if s.id == "click_2")
    assert recorded.risk is RiskClass.IRREVERSIBLE
    assert run.capability.tool_schema()["requires_approval"] is True


# ---------------------------------------------------------------------------
# Getting stuck
# ---------------------------------------------------------------------------

def test_a_bad_ref_is_feedback_not_a_crash():
    """The model gets told exactly why its choice was refused, and carries on."""
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Member Search",
                 reasoning="open"),
        Decision(verb=Verb.CLICK, ref="button#99", reasoning="click something"),
        Decision(verb=Verb.CLICK, ref="button#2", expect_text="Member Detail",
                 reasoning="run the search"),
        Decision(verb=Verb.READ, ref="cell#0", output_name="savings_balance",
                 reasoning="read the balance"),
        Decision(verb=Verb.FINISH, expect_text="Member Detail", done_reason="done"),
    ])
    surface, run = discover(transcript, screens=[SEARCH, SEARCH, DETAIL, DETAIL])

    assert run.ok, run.error
    rejected = next(e for e in run.transcript if e.n == 2)
    assert rejected.outcome == "REJECTED"
    assert "no control 'button#99'" in rejected.note
    # The bad ref produced no step and no action — only feedback.
    assert not any(s.id == "click_2" for s in run.capability.steps)
    assert [a.kind.value for a in surface.acted] == ["navigate", "click", "read"]


def test_repeating_the_same_action_is_detected_as_stuck():
    same = Decision(verb=Verb.CLICK, ref="button#2", reasoning="try again")
    transcript = good_transcript(decisions=[same, same, same, same])
    _, run = discover(transcript, screens=[SEARCH] * 8)

    assert not run.ok
    assert run.intervention.kind is InterventionKind.STUCK
    assert "repeated the same action" in run.intervention.summary


def test_running_out_of_budget_raises_an_intervention_not_an_exception():
    wander = [Decision(verb=Verb.NAVIGATE, value=f"/page{i}", reasoning="looking")
              for i in range(10)]
    _, run = discover(transcript=good_transcript(decisions=wander),
                      screens=[SEARCH] * 12,
                      config=DiscoveryConfig(settle_ms=0, max_steps=4))

    assert not run.ok
    assert run.intervention.kind is InterventionKind.STUCK
    assert "ran out of steps" in run.intervention.summary
    assert run.turns_used == 4


def test_a_model_that_gives_up_is_an_intervention_not_a_crash():
    """The transcript runs out, which is how `ReplayedModel` expresses a refusal."""
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", reasoning="open")])
    _, run = discover(transcript, screens=[SEARCH] * 4)

    assert not run.ok
    assert run.intervention.kind is InterventionKind.UNKNOWN_STATE


def test_discovery_obeys_the_allowlist_before_it_explores_anything():
    surface = ScriptedSurface([SEARCH])
    loop = DiscoveryLoop(surface, ReplayedModel(good_transcript()),
                         Guard(Policy(allowed_origins=["https://elsewhere.example"])),
                         FAST)
    run = loop.run("look up a member", spec())

    assert not run.ok
    assert "origin-allowlist" in run.error
    assert surface.acted == []


def test_an_incoherent_flow_is_caught_by_the_schema_not_shipped():
    """The model finishes without ever reading the declared output. The schema's
    own validator refuses it, so no artifact is produced."""
    transcript = good_transcript(decisions=[
        Decision(verb=Verb.NAVIGATE, value="/app", expect_text="Member Search",
                 reasoning="open"),
        Decision(verb=Verb.FINISH, expect_text="Member Search", done_reason="done"),
    ])
    _, run = discover(transcript, screens=[SEARCH, SEARCH])

    assert not run.ok
    assert "savings_balance" in run.error
    assert run.capability is None


# ---------------------------------------------------------------------------
# The one that closes the loop
# ---------------------------------------------------------------------------

def test_a_discovered_capability_actually_replays():
    """Discover, then replay what was discovered — on a fresh surface, with no
    model anywhere in the second half.

    This is the claim the entire system rests on. Every other test checks one
    half; only this one checks that the halves fit.
    """
    _, run = discover(good_transcript())
    assert run.ok, run.error

    fresh = ScriptedSurface([SEARCH, SEARCH, DETAIL])
    result = ReplayEngine(fresh, ReplayConfig(settle_ms=0), guard()).run(
        run.capability, {"member_id": "12345"})

    assert result.status is ReplayStatus.SUCCESS, result.error
    assert result.outputs == {"savings_balance": Decimal("4812.55")}
    assert result.used_model is False
    # Nothing drifted: the chain resolved exactly where discovery recorded it.
    assert result.drifted_steps == []


def test_the_discovered_artifact_survives_a_file_round_trip():
    """It has to be a file — that is the deliverable."""
    from cua.artifact.models import Capability
    _, run = discover(good_transcript())
    back = Capability.model_validate_json(run.capability.model_dump_json())
    assert back.model_dump() == run.capability.model_dump()


def test_the_discovery_transcript_is_redacted():
    """The transcript is a deliverable, so it gets the same treatment as the
    artifact — including the stored OBSERVATION, which is a rendering of a page
    showing the member's id, name and balances. The model saw the real thing;
    what we write down does not contain it.

    Found by a sweep that simply grepped every committed evidence file for the
    member id.
    """
    _, run = discover(good_transcript())

    assert run.ok, run.error
    assert "12345" not in run.summary()
    assert "12345" not in run.goal
    for entry in run.transcript:
        assert "12345" not in entry.observation
        assert "12345" not in entry.decision
        assert "12345" not in (entry.note or "")
    # ...but it really was typed into the application.
    typed = next(s for s in run.capability.steps if s.id == "type_2")
    assert typed.value == "${inputs.member_id}"


def test_a_checkpoint_containing_an_input_value_is_parameterised():
    """Found by the first REAL model run, and it was a correctness bug, not just
    a leak.

    Claude picked the member id itself as proof the search worked — a genuinely
    good checkpoint ("did we open the RIGHT record?"), and one that hard-coded
    12345 into the artifact. Every other member would have failed it.
    """
    # The detail page shows the member id, exactly as the real app does — which
    # is why the model reached for it as a checkpoint in the first place.
    detail = screen("detail", "Member Detail", "12345", "Savings",
                    controls=(Control(role="cell", anchor="Savings", value="4,812.55"),),
                    location=f"{ORIGIN}/members/12345")
    transcript = good_transcript()
    transcript.decisions[2] = Decision(
        verb=Verb.CLICK, ref="button#2", expect_text="12345",
        reasoning="Submit the member search for ID 12345 to load their record")
    _, run = discover(transcript, screens=[SEARCH, SEARCH, detail])
    assert run.ok, run.error

    step = next(s for s in run.capability.steps if s.id == "click_3")
    assert step.checkpoint.text == "${inputs.member_id}"
    # Model-authored prose is parameterised too — it is committed with the artifact.
    assert "12345" not in step.description
    assert "12345" not in run.capability.model_dump_json()


def test_a_parameterised_checkpoint_is_substituted_at_replay_time():
    """And it has to actually work: the point of recording it was the check."""
    from cua.replay.engine import ReplayConfig, ReplayEngine

    detail = screen("detail", "Member Detail", "12345", "Savings",
                    controls=(Control(role="cell", anchor="Savings", value="4,812.55"),),
                    location=f"{ORIGIN}/members/12345")
    transcript = good_transcript()
    transcript.decisions[2] = Decision(verb=Verb.CLICK, ref="button#2",
                                       expect_text="12345", reasoning="search")
    _, run = discover(transcript, screens=[SEARCH, SEARCH, detail])
    assert run.ok, run.error

    fresh = ScriptedSurface([SEARCH, SEARCH, detail])
    result = ReplayEngine(fresh, ReplayConfig(settle_ms=0), guard()).run(
        run.capability, {"member_id": "12345"})
    assert result.status is ReplayStatus.SUCCESS

    # ...and the same artifact against a DIFFERENT member checks that member.
    other = screen("detail", "Member Detail", "22222", "Savings",
                   controls=(Control(role="cell", anchor="Savings", value="88.20"),),
                   location=f"{ORIGIN}/members/22222")
    fresh2 = ScriptedSurface([SEARCH, SEARCH, other])
    result2 = ReplayEngine(fresh2, ReplayConfig(settle_ms=0), guard()).run(
        run.capability, {"member_id": "22222"})
    assert result2.status is ReplayStatus.SUCCESS, result2.error
