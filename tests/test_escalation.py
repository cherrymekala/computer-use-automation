"""Control transfer, tested as a state machine.

These cover the branches: nobody answers, someone answers and fixes it, someone
answers and has already done the work, someone leaves the session somewhere it
should not be. All of that is about ordering and trust, not about browsers.

The claim these CANNOT test is the one  actually makes — that a *separate
client* operated the *same live session*. A fake operator that mutates our own
object proves nothing about that. `tools/escalation_demo.py` proves it over real
CDP, and records the tab id either side.
"""
from __future__ import annotations

import io

from cua.artifact.models import (
    AppBinding,
    Capability,
    Condition,
    ConditionKind,
    InputParam,
    OutcomeClass,
    OutcomeRule,
    Sensitivity,
    Step,
)
from cua.escalation.handoff import (
    ConsoleOperator,
    Handoff,
    NoOperator,
    Operator,
    Resume,
)
from cua.intervention import InterventionKind, InterventionRequest
from cua.replay.engine import ReplayConfig, ReplayEngine
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from cua.surface.types import ActionKind, Locator, Strategy, Target
from tests.fakes import Control, ScriptedSurface, screen

ORIGIN = "http://127.0.0.1:8099"
NO_WAIT = ReplayConfig(settle_ms=0)


def guard() -> Guard:
    return Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False))


def capability() -> Capability:
    """Two steps. The second can expire, which is what a person can fix."""
    return Capability(
        id="lookup_member_balance",
        name="Look up a member",
        description="Open a member's record.",
        app=AppBinding(surface="web", vendor="meridian-core-banking",
                       product_version="4.2", entry_point="/app",
                       allowed_origins=[ORIGIN]),
        inputs=[InputParam(name="member_id", type="string", description="id",
                           pattern=r"^\d{5}$", sensitivity=Sensitivity.PII)],
        steps=[
            Step(id="open_app", description="Open the shell",
                 action=ActionKind.NAVIGATE, value="/app",
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Member Search")),
            Step(id="submit_search", description="Run the search",
                 action=ActionKind.CLICK,
                 target=Target(primary=Locator(strategy=Strategy.ROLE_NAME,
                                               role="button", name="Search Member")),
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Member Detail")),
        ],
        outcomes=[OutcomeRule(
            when=Condition(kind=ConditionKind.TEXT_PRESENT, text="Session Expired"),
            classify=OutcomeClass.NEEDS_HUMAN, code="SESSION_EXPIRED",
            message="A person can sign back in and hand control back.")],
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="Member Detail"),
    )


SEARCH = screen("search", "Member Search",
                controls=(Control(role="button", name="Search Member"),),
                location=f"{ORIGIN}/app")
EXPIRED = screen("expired", "Session Expired", location=f"{ORIGIN}/app")
#: The screen a person lands on after signing back in. Named distinctly from
#: SEARCH so the fake operator can jump to THIS one rather than to the first
#: screen that happens to share the name.
SIGNED_BACK_IN = screen("signed_back_in", "Member Search",
                        controls=(Control(role="button", name="Search Member"),),
                        location=f"{ORIGIN}/app")
DETAIL = screen("detail", "Member Detail", location=f"{ORIGIN}/members/12345")


class FakeOperator:
    """A person, simulated by moving the scripted surface somewhere else.

    Honest about what it is: this exercises the engine's ordering, and proves
    nothing about session sharing. See the module docstring.
    """

    name = "fake-operator"

    def __init__(self, surface: ScriptedSurface, *, goto: str | None = None,
                 resumed: bool = True, new_tab: bool = False) -> None:
        self.surface = surface
        self.goto = goto
        self.resumed = resumed
        self.new_tab = new_tab
        self.handoffs: list[Handoff] = []

    def take_over(self, handoff: Handoff) -> Resume:
        self.handoffs.append(handoff)
        if not self.resumed:
            return Resume(resumed=False, by=self.name, note="nobody available")
        if self.goto:
            self.surface.goto(self.goto)
        if self.new_tab:
            self.surface.tab_id = "tab-2"   # as a relaunched browser would look
        return Resume(resumed=True, by=self.name, note="signed back in")


def run(surface: ScriptedSurface, operator: Operator | None = None):
    return ReplayEngine(surface, NO_WAIT, guard(), operator).run(
        capability(), {"member_id": "12345"})


# ---------------------------------------------------------------------------

def test_without_an_operator_the_run_ends_as_needs_human():
    """Unchanged behaviour, and the deliberate default. 'Nobody configured an
    operator' must never silently become 'waited for a person who never came'."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED])
    result = run(surface)

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert result.outcome_code == "SESSION_EXPIRED"
    # The offer is still RECORDED, even though nobody was there to take it. An
    # audit trail that omits "we escalated and no operator was configured" cannot
    # answer the question anyone actually asks after a failed overnight run.
    assert [(h.operator, h.resumed) for h in result.handoffs] == [("none", False)]


def test_an_operator_who_declines_is_a_normal_outcome():
    """. An escalation path that can only succeed is one that hangs."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED])
    result = run(surface, FakeOperator(surface, resumed=False))

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert len(result.handoffs) == 1
    handoff = result.handoffs[0]
    assert handoff.resumed is False
    assert handoff.step_id == "submit_search"
    assert handoff.reason == "SESSION_EXPIRED"


def test_a_resumed_handoff_retries_the_step_and_the_run_completes():
    """The whole point: a person fixes the session, and the automation carries on
    from where it paused rather than starting again."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    operator = FakeOperator(surface, goto="signed_back_in")
    result = run(surface, operator)

    assert result.status is ReplayStatus.SUCCESS
    step = next(s for s in result.steps if s.step_id == "submit_search")
    assert step.escalations == 1
    assert step.outcome_code is None      # the expiry was resolved, not reported
    assert result.handoffs[0].resumed is True


def test_the_operator_is_shown_where_to_attach_and_what_is_on_screen():
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    operator = FakeOperator(surface, goto="signed_back_in")
    run(surface, operator)

    handoff = operator.handoffs[0]
    assert handoff.transferable
    assert handoff.attach_url == "cdp://scripted"
    assert handoff.request.kind is InterventionKind.SESSION
    assert "Session Expired" in handoff.request.visible_text
    # An operator needs to be told what to DO, not just that something broke.
    assert "hand control back" in handoff.request.asked_of_human
    assert "Session Expired" in handoff.render()


def test_a_person_who_already_did_the_step_does_not_have_it_done_again():
    """, and the dangerous case.

    The operator signs in AND runs the search themselves. The step's checkpoint
    now holds, so re-running the action would submit it twice — on a read that is
    waste, on the open-an-account step it is a second account.
    """
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, DETAIL])
    operator = FakeOperator(surface, goto="detail")
    result = run(surface, operator)

    assert result.status is ReplayStatus.SUCCESS
    clicks = [a for a in surface.acted if a.kind is ActionKind.CLICK]
    assert len(clicks) == 1, "the step was performed twice after the handoff"
    step = next(s for s in result.steps if s.step_id == "submit_search")
    assert step.escalations == 1 and step.checkpoint_ok is True


def test_a_person_who_leaves_the_session_off_the_allowlist_blocks_the_run():
    """Resume is an untrusted state transition. They may have wandered off to an
    SSO host, or another application entirely."""
    elsewhere = screen("sso", "Sign in", location="https://sso.example.net/login")
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, elsewhere, elsewhere])
    result = run(surface, FakeOperator(surface, goto="sso"))

    assert result.status is ReplayStatus.BLOCKED
    assert "sso.example.net" in str(result.gates[-1].reason)
    assert result.handoffs[0].resumed is True   # they did resume; we refused it


def test_a_step_is_handed_over_at_most_once():
    """A human hands back and it immediately needs a human again: that is not
    progress, it is a loop with a person inside it."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, EXPIRED, EXPIRED, EXPIRED])
    operator = FakeOperator(surface)          # resumes, but fixes nothing
    result = run(surface, operator)

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert len(operator.handoffs) == 1
    assert next(s for s in result.steps if s.step_id == "submit_search").escalations == 1


def test_the_handoff_record_can_show_a_different_tab():
    """The falsifiability check. A relaunched browser looks exactly like this, and
    the record says so rather than quietly claiming the session was shared."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    result = run(surface, FakeOperator(surface, goto="signed_back_in", new_tab=True))

    handoff = result.handoffs[0]
    assert handoff.before["target_id"] == "tab-1"
    assert handoff.after["target_id"] == "tab-2"
    assert handoff.same_tab is False
    assert "DIFFERENT TAB" in handoff.line()


def test_the_handoff_record_shows_the_same_tab_when_it_is_the_same_tab():
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    result = run(surface, FakeOperator(surface, goto="signed_back_in"))

    handoff = result.handoffs[0]
    assert handoff.same_tab is True
    assert handoff.before["cookies"] == "session"


def test_the_audit_trail_including_handoffs_survives_serialisation():
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    result = run(surface, FakeOperator(surface, goto="signed_back_in"))
    from cua.replay.result import ReplayResult
    back = ReplayResult.model_validate_json(result.model_dump_json())
    assert back.handoffs[0].same_tab is True


# ---------------------------------------------------------------------------
# The operators themselves
# ---------------------------------------------------------------------------

def request() -> InterventionRequest:
    return InterventionRequest(kind=InterventionKind.SESSION, run_id="r1",
                               summary="needs a person", asked_of_human="sign in")


def test_no_operator_declines_without_blocking():
    assert NoOperator().take_over(
        Handoff(request=request(), attach_url=None)).resumed is False


def test_the_console_operator_treats_abort_as_a_refusal():
    handoff = Handoff(request=request(), attach_url="http://127.0.0.1:9222")
    assert ConsoleOperator(stream=io.StringIO("abort\n")).take_over(handoff).resumed is False
    assert ConsoleOperator(stream=io.StringIO("\n")).take_over(handoff).resumed is True


def test_a_session_with_no_debugging_port_cannot_be_handed_over():
    """Said plainly rather than offering a takeover that cannot happen."""
    handoff = Handoff(request=request(), attach_url=None)
    assert not handoff.transferable
    assert "cannot be handed over" in handoff.render()
    assert ConsoleOperator(stream=io.StringIO("\n")).take_over(handoff).resumed is False


# ---------------------------------------------------------------------------
# Declared resume points — a person's fix can rewind the application
# ---------------------------------------------------------------------------

def resumable() -> Capability:
    """Same flow, but it says where to restart after a handoff."""
    return capability().model_copy(update={"resume_from": "open_app"})


def test_a_handoff_restarts_from_the_declared_resume_point():
    """Found by running the real thing: signing back in lands a person on a fresh
    search form, so everything the earlier steps set up is gone. Re-running only
    the failed step would submit an empty form.
    """
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, SEARCH, DETAIL])
    operator = FakeOperator(surface, goto="signed_back_in")
    result = ReplayEngine(surface, NO_WAIT, guard(), operator).run(
        resumable(), {"member_id": "12345"})

    assert result.status is ReplayStatus.SUCCESS
    # The trace shows the restart rather than hiding it: both passes are recorded.
    assert [s.step_id for s in result.steps] == [
        "open_app", "submit_search", "open_app", "submit_search"]


def test_without_a_resume_point_only_the_failed_step_is_retried():
    """The default, and correct when the fix was local — a dismissed dialog, an
    approval granted. Restarting a whole flow for that would be wasteful and, for
    a capability with an irreversible step, dangerous."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED, SIGNED_BACK_IN, DETAIL])
    operator = FakeOperator(surface, goto="signed_back_in")
    result = ReplayEngine(surface, NO_WAIT, guard(), operator).run(
        capability(), {"member_id": "12345"})

    assert result.status is ReplayStatus.SUCCESS
    assert [s.step_id for s in result.steps] == ["open_app", "submit_search"]


def test_a_rewind_happens_at_most_once():
    """A second rewind means the handoff fixed nothing, and looping a person
    through the same failure is worse than reporting it."""
    surface = ScriptedSurface([SEARCH, SEARCH, EXPIRED] + [SEARCH, EXPIRED] * 4)
    operator = FakeOperator(surface)          # resumes, fixes nothing
    result = ReplayEngine(surface, NO_WAIT, guard(), operator).run(
        resumable(), {"member_id": "12345"})

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert len(operator.handoffs) <= 2
    assert sum(1 for s in result.steps if s.step_id == "open_app") <= 2


def test_a_resume_point_must_name_a_real_step():
    """Caught at load time, like every other artifact inconsistency."""
    import pytest
    with pytest.raises(ValueError, match="resume_from"):
        capability().model_copy(update={"resume_from": "no_such_step"}).model_validate(
            capability().model_dump() | {"resume_from": "no_such_step"})
