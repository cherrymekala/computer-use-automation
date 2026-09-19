"""The guardrails, tested as guardrails.

A control nobody has tried to get past is a claim, not a control. So these tests
are written from the attacker's side where possible: what happens when a
capability asks for more reach than it was granted, when an approval is reused
for a version it was not issued for, when the app redirects somewhere else.
"""
from __future__ import annotations

import io

import pytest

from cua.artifact.models import (
    AppBinding,
    Capability,
    Condition,
    ConditionKind,
    Extraction,
    InputParam,
    OutputField,
    RiskClass,
    Sensitivity,
    Status,
    Step,
)
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.approval import (
    Approval,
    ApprovalRequest,
    ConsoleApprover,
    DenyAll,
    PreApproved,
)
from cua.safety.policy import Guard, IrreversibleRule, Policy, Verdict, origin_of
from cua.safety.redaction import Redactor
from cua.surface.types import ActionKind, Locator, Strategy, Target
from tests.fakes import Control, ScriptedSurface, screen

ORIGIN = "https://meridian.example.com"
NO_WAIT = ReplayConfig(settle_ms=0)


# ---------------------------------------------------------------------------
# Origins
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://meridian.example.com/app", "https://meridian.example.com"),
    ("https://MERIDIAN.Example.COM/app", "https://meridian.example.com"),
    # A default port must normalise away, or an allowlist entry silently fails to
    # match its own application — the classic way an allowlist gets "temporarily"
    # widened to make something work.
    ("https://meridian.example.com:443/x", "https://meridian.example.com"),
    ("http://127.0.0.1:8099/app", "http://127.0.0.1:8099"),
    ("/members/search", None),          # relative: the surface reports no origin
    ("", None),
    ("not a url", None),
])
def test_origin_normalisation(url, expected):
    assert origin_of(url) == expected


def test_a_lookalike_host_is_not_the_allowed_host():
    """Substring matching would accept all of these. Origin equality does not."""
    allowed = Policy(allowed_origins=[ORIGIN]).normalised_origins
    for evil in ("https://meridian.example.com.attacker.net/app",
                 "https://notmeridian.example.com/app",
                 "http://meridian.example.com/app"):        # scheme downgrade
        assert origin_of(evil) not in allowed


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------

def capability(*, origins: list[str] | None = None, status: Status = Status.APPROVED,
               risk: RiskClass = RiskClass.SAFE) -> Capability:
    return Capability(
        id="open_subaccount",
        name="Open a sub-account",
        description="Opens a sub-account for a member.",
        status=status,
        app=AppBinding(surface="web", vendor="meridian-core-banking",
                       product_version="4.2", entry_point="/app",
                       allowed_origins=[ORIGIN] if origins is None else origins),
        inputs=[InputParam(name="member_id", type="string", description="id",
                           pattern=r"^\d{5}$", sensitivity=Sensitivity.PII),
                InputParam(name="deposit", type="string", description="amount",
                           sensitivity=Sensitivity.INTERNAL)],
        outputs=[OutputField(name="reference", type="string", description="ref")],
        steps=[
            Step(id="open_app", description="Open the shell",
                 action=ActionKind.NAVIGATE, value="/app",
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT, text="Open Sub-Account")),
            Step(id="create_account", description="Submit the new account form",
                 action=ActionKind.CLICK, risk=risk,
                 target=Target(primary=Locator(strategy=Strategy.ROLE_NAME,
                                               role="button", name="Create Account")),
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Sub-Account Created")),
            Step(id="read_ref", description="Read the reference", action=ActionKind.READ,
                 target=Target(primary=Locator(strategy=Strategy.ANCHOR_RELATIVE,
                                               role="cell", anchor="Reference")),
                 extract=Extraction(output="reference", transform="trim")),
        ],
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="Sub-Account Created"),
    )


def test_a_capability_cannot_grant_itself_reach_it_was_not_given():
    """The asymmetry that makes the allowlist a control at all.

    Without it the effective allowlist lives in the artifact — and the artifact is
    written by a model.
    """
    guard = Guard(Policy(allowed_origins=[ORIGIN]))
    greedy = capability(origins=[ORIGIN, "https://someone-elses-bank.example.com"])

    decision = guard.admit(greedy)
    assert decision.verdict is Verdict.DENY
    assert decision.rule == "origin-allowlist"
    assert "someone-elses-bank" in decision.reason


def test_a_capability_may_restrict_itself_further():
    guard = Guard(Policy(allowed_origins=[ORIGIN, "https://other.example.com"]))
    assert guard.admit(capability(origins=[ORIGIN])).allowed
    assert guard.effective_origins(capability(origins=[ORIGIN])) == {ORIGIN}


def test_a_web_capability_that_declares_no_origins_is_refused():
    """Silence is not permission. Nothing says where this would go."""
    guard = Guard(Policy(allowed_origins=[ORIGIN]))
    decision = guard.admit(capability(origins=[]))
    assert decision.verdict is Verdict.DENY
    assert "declares no allowed_origins" in decision.reason


def test_an_empty_policy_allows_nothing():
    """Empty means empty, not 'unset, so everything'."""
    assert not Guard(Policy(allowed_origins=[])).admit(capability()).allowed


def test_a_capability_with_too_many_steps_is_refused():
    guard = Guard(Policy(allowed_origins=[ORIGIN], max_steps=2))
    assert "exceeds the limit" in guard.admit(capability()).reason


# ---------------------------------------------------------------------------
# The risk gate
# ---------------------------------------------------------------------------

def request_for(cap: Capability, step_id: str = "create_account") -> ApprovalRequest:
    return ApprovalRequest(run_id="r1", capability_id=cap.id,
                           capability_version=cap.version, step_id=step_id,
                           step_description="Submit the new account form",
                           inputs={"member_id": "<member_id>", "deposit": "500.00"})


def test_a_safe_step_is_never_gated():
    guard = Guard(Policy(allowed_origins=[ORIGIN]), DenyAll())
    cap = capability(risk=RiskClass.SAFE)
    step = next(s for s in cap.steps if s.id == "create_account")
    assert guard.check_step(cap, step, request_for(cap)).allowed


def test_an_irreversible_step_is_denied_when_nobody_is_there_to_approve_it():
    """`DenyAll` is the default approver. An unattended agent must not be able to
    open an account because nobody configured anything."""
    guard = Guard(Policy(allowed_origins=[ORIGIN]))
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    step = next(s for s in cap.steps if s.id == "create_account")

    decision = guard.check_step(cap, step, request_for(cap))
    assert decision.verdict is Verdict.DENY
    assert decision.rule == "approval"


def test_a_policy_can_forbid_irreversible_actions_outright():
    guard = Guard(Policy(allowed_origins=[ORIGIN], irreversible=IrreversibleRule.DENY),
                  PreApproved({"open_subaccount@1.0.0#create_account"}))
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    step = next(s for s in cap.steps if s.id == "create_account")

    decision = guard.check_step(cap, step, request_for(cap))
    # The approver would have said yes. The policy never asks it.
    assert decision.verdict is Verdict.DENY
    assert decision.rule == "risk-gate"


def test_an_approval_is_bound_to_the_exact_version_it_was_issued_for():
    """The control that makes approval mean something.

    Approve a capability once and let it run forever, and the day someone
    re-records it after a vendor upgrade, the standing approval silently covers a
    flow nobody reviewed. Binding to capability@version#step means a re-record
    invalidates it by construction.
    """
    guard = Guard(Policy(allowed_origins=[ORIGIN]),
                  PreApproved({"open_subaccount@1.0.0#create_account"}))
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    step = next(s for s in cap.steps if s.id == "create_account")

    assert guard.check_step(cap, step, request_for(cap)).allowed

    rerecorded = cap.model_copy(update={"version": "1.0.1"})
    stale = guard.check_step(rerecorded, step, request_for(rerecorded))
    assert stale.verdict is Verdict.DENY
    assert "no pre-approval covers open_subaccount@1.0.1#create_account" in stale.reason


def test_an_approval_for_one_step_does_not_cover_another():
    guard = Guard(Policy(allowed_origins=[ORIGIN]),
                  PreApproved({"open_subaccount@1.0.0#some_other_step"}))
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    step = next(s for s in cap.steps if s.id == "create_account")
    assert not guard.check_step(cap, step, request_for(cap)).allowed


def test_the_console_approver_defaults_to_no():
    """Anything other than an explicit yes is a no — including a stray newline."""
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    for answer in ("\n", "no\n", "maybe\n", ""):
        approver = ConsoleApprover(stream=io.StringIO(answer))
        assert approver.review(request_for(cap)).granted is False
    assert ConsoleApprover(stream=io.StringIO("y\n")).review(request_for(cap)).granted


def test_an_approver_only_ever_sees_redacted_inputs():
    """The approval prompt is also a log line and often an audit record."""
    cap = capability()
    redact = Redactor.for_run(cap, {"member_id": "12345", "deposit": "500.00"})
    summary = redact.summarise_inputs({"member_id": "12345", "deposit": "500.00"})

    assert summary["member_id"] == "<member_id>"
    # ...but not so redacted that nobody can make a decision. "Open an account for
    # <member_id>" is not enough to approve; the amount is what makes it reviewable.
    assert summary["deposit"] == "500.00"


# ---------------------------------------------------------------------------
# Where the app actually took us
# ---------------------------------------------------------------------------

def test_a_redirect_off_the_allowlist_is_caught():
    guard = Guard(Policy(allowed_origins=[ORIGIN]))
    cap = capability()
    assert guard.check_location(cap, f"{ORIGIN}/members/12345").allowed

    strayed = guard.check_location(cap, "https://sso.identity-provider.example/login")
    assert strayed.verdict is Verdict.DENY
    assert "outside" in strayed.reason


def test_a_surface_with_no_origin_is_not_treated_as_a_violation():
    """A desktop window has no URL. Denying there would smuggle a web-only concept
    into a surface-agnostic engine; the control verifies what the surface can
    actually report, and says so."""
    guard = Guard(Policy(allowed_origins=[ORIGIN]))
    assert guard.check_location(capability(), "Meridian Core Banking - Member Detail").allowed


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

def test_redaction_masks_the_longest_value_first():
    """Masking '1234' before '12345' leaves '<member_id>5' — worse than nothing,
    because it looks redacted."""
    cap = capability()
    redact = Redactor.for_run(cap, {"member_id": "12345", "deposit": "500.00"})
    assert redact.text("could not fill '12345'") == "could not fill '<member_id>'"


def test_a_secret_input_is_masked_like_pii():
    cap = capability()
    cap.inputs[1].sensitivity = Sensitivity.SECRET
    redact = Redactor.for_run(cap, {"member_id": "12345", "deposit": "hunter2"})
    assert "hunter2" not in (redact.text("typed hunter2 into the box") or "")


def test_a_non_sensitive_value_is_left_alone():
    cap = capability()
    redact = Redactor.for_run(cap, {"member_id": "12345", "deposit": "500.00"})
    assert redact.text("deposit was 500.00") == "deposit was 500.00"


# ---------------------------------------------------------------------------
# End to end through the engine
# ---------------------------------------------------------------------------

FORM = screen("form", "Open Sub-Account",
              controls=(Control(role="button", name="Create Account"),),
              location=f"{ORIGIN}/members/12345/accounts/new")
DONE = screen("done", "Sub-Account Created",
              controls=(Control(role="cell", anchor="Reference", value="SUB-9F2C11"),),
              location=f"{ORIGIN}/members/12345/accounts/new")


def run(guard: Guard, cap: Capability, screens=None):
    surface = ScriptedSurface(screens or [FORM, FORM, DONE, DONE])
    result = ReplayEngine(surface, NO_WAIT, guard).run(
        cap, {"member_id": "12345", "deposit": "500.00"})
    return surface, result


def test_the_irreversible_step_is_stopped_and_the_safe_steps_already_ran():
    """Why the gate is per step and not around the whole run: the reads happen,
    and only the write stops and asks."""
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    surface, result = run(Guard(Policy(allowed_origins=[ORIGIN],
                                       require_approved_artifact=False)), cap)

    assert result.status is ReplayStatus.BLOCKED
    assert result.failed_step == "create_account"
    assert [s.step_id for s in result.steps] == ["open_app", "create_account"]
    # The click never happened.
    assert [a.kind for a in surface.acted] == [ActionKind.NAVIGATE]


def test_with_an_approval_the_same_run_completes():
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    guard = Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False),
                  PreApproved({"open_subaccount@1.0.0#create_account"}))
    surface, result = run(guard, cap)

    assert result.status is ReplayStatus.SUCCESS
    assert result.outputs == {"reference": "SUB-9F2C11"}


def test_every_irreversible_step_is_audited_whichever_way_it_went():
    """An audit trail that records only denials cannot prove anything."""
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    guard = Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False),
                  PreApproved({"open_subaccount@1.0.0#create_account"}, approver="jo@bank"))
    _, result = run(guard, cap)

    gate = next(g for g in result.gates if g.step_id == "create_account")
    assert gate.verdict == "allow" and gate.approved is True
    assert gate.approver == "jo@bank"
    # ...and read-only steps do not each get a line saying "this was a read".
    assert [g.step_id for g in result.gates] == [None, "create_account"]


def test_the_audit_trail_survives_serialisation():
    cap = capability(risk=RiskClass.IRREVERSIBLE)
    _, result = run(Guard(Policy(allowed_origins=[ORIGIN],
                                 require_approved_artifact=False)), cap)
    from cua.replay.result import ReplayResult
    back = ReplayResult.model_validate_json(result.model_dump_json())
    assert [g.rule for g in back.gates] == [g.rule for g in result.gates]


def test_a_run_that_strays_off_the_allowlist_is_blocked_mid_flow():
    elsewhere = screen("sso", "Sign in", location="https://sso.example.net/login")
    cap = capability(risk=RiskClass.SAFE)
    surface, result = run(Guard(Policy(allowed_origins=[ORIGIN],
                                       require_approved_artifact=False)),
                          cap, [FORM, elsewhere, elsewhere, elsewhere])

    assert result.status is ReplayStatus.BLOCKED
    assert "sso.example.net" in (result.error or "")
