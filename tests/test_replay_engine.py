"""What the replay engine must get right.

Every test here corresponds to a claim made in REPORT.md. If a claim cannot be
expressed as a test against a scripted surface, it is probably not a claim about
the engine.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from cua.artifact.models import (
    AppBinding,
    Capability,
    Condition,
    ConditionKind,
    Extraction,
    InputParam,
    OutcomeClass,
    OutcomeRule,
    OutputField,
    Recovery,
    RecoveryAction,
    Sensitivity,
    Status,
    Step,
)
from cua.replay.engine import ReplayConfig, ReplayEngine, validate_inputs
from cua.replay.result import ReplayResult, ReplayStatus
from cua.safety.approval import DenyAll, PreApproved
from cua.safety.policy import Guard, IrreversibleRule, Policy
from cua.surface.types import ActionKind, Locator, Strategy, Target
from tests.fakes import Control, ScriptedSurface, screen

FRAME = "main"
NO_WAIT = ReplayConfig(settle_ms=0)

ORIGIN = "http://127.0.0.1:8099"

#: Every engine test has to state a policy, and that is not boilerplate: the
#: engine fails closed, so a test that forgot one would be BLOCKED rather than
#: quietly ungoverned. `require_approved_artifact=False` is the human-attended
#: setting; the unattended default is tested on its own below.
ATTENDED = Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False))


def replay(surface, cap, inputs, guard: Guard | None = None):
    return ReplayEngine(surface, NO_WAIT, guard or ATTENDED).run(cap, inputs)


# ---------------------------------------------------------------------------
# The capability under test — the same flow as tools/schema_demo.py
# ---------------------------------------------------------------------------

def member_id_field() -> Target:
    """Chain matching the real app: no accessible name, no label, reachable only
    by its anchor. `recorded_index=2` says so — that is what drift compares to."""
    return Target(
        primary=Locator(strategy=Strategy.ROLE_NAME, role="textbox", name="Member ID"),
        fallbacks=[
            Locator(strategy=Strategy.LABEL_TEXT, name="Member ID"),
            Locator(strategy=Strategy.ANCHOR_RELATIVE, role="textbox", anchor="Member ID"),
        ],
        recorded_index=2,
    )


def search_button() -> Target:
    return Target(
        primary=Locator(strategy=Strategy.ROLE_NAME, role="button", name="Search Member"),
        recorded_index=0,
    )


def balance_cell() -> Target:
    return Target(primary=Locator(strategy=Strategy.TEXT, text="savings-balance"),
                  recorded_index=0)


def build(*, extra_outcomes: list[OutcomeRule] | None = None,
          cap_outcomes: list[OutcomeRule] | None = None,
          status: Status = Status.APPROVED) -> Capability:
    return Capability(
        id="lookup_member_balance",
        name="Look up a member's savings balance",
        description="Return a member's savings balance.",
        status=status,
        app=AppBinding(surface="web", vendor="meridian-core-banking",
                       product_version="4.2", entry_point="/app",
                       allowed_origins=[ORIGIN]),
        inputs=[InputParam(name="member_id", type="string",
                           description="5-digit member id", pattern=r"^\d{5}$",
                           sensitivity=Sensitivity.PII, example="12345")],
        outputs=[OutputField(name="savings_balance", type="money",
                             description="Savings balance.",
                             sensitivity=Sensitivity.INTERNAL)],
        steps=[
            Step(id="open_app", description="Open the shell", action=ActionKind.NAVIGATE,
                 value="/app",
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT, text="Member Search")),
            Step(id="enter_member_id", description="Type the member id",
                 action=ActionKind.TYPE, target=member_id_field(),
                 value="${inputs.member_id}"),
            Step(id="submit_search", description="Run the search", action=ActionKind.CLICK,
                 target=search_button(),
                 outcomes=[
                     OutcomeRule(when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                                text="No member found"),
                                 classify=OutcomeClass.BUSINESS_OUTCOME,
                                 code="MEMBER_NOT_FOUND",
                                 message="No member exists with that ID."),
                     OutcomeRule(when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                                text="Session Expired"),
                                 classify=OutcomeClass.NEEDS_HUMAN,
                                 code="SESSION_EXPIRED",
                                 message="Someone can sign back in."),
                     OutcomeRule(when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                                text="Server Error"),
                                 classify=OutcomeClass.HARD_FAILURE,
                                 code="APP_ERROR", message="The application failed."),
                     *(extra_outcomes or []),
                 ],
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT, text="Member Detail")),
            Step(id="read_balance", description="Read the savings balance",
                 action=ActionKind.READ, target=balance_cell(),
                 extract=Extraction(output="savings_balance", transform="money")),
        ],
        outcomes=cap_outcomes or [],
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="Member Detail"),
    )


SEARCH = screen(
    "search", "Member Search", "Meridian Core Banking",
    controls=(
        Control(role="textbox", anchor="Member ID"),        # no name, no label
        Control(role="textbox", name="Branch code", labelled=True),
        Control(role="button", name="Search Member"),
    ),
)
DETAIL = screen(
    "detail", "Member Detail", "Dana Whitfield", "Savings",
    controls=(Control(role="cell", text="savings-balance", value="4,812.55"),),
)


def engine_for(screens, **cfg) -> ScriptedSurface:
    return ScriptedSurface(screens)


# ---------------------------------------------------------------------------

def test_happy_path_returns_typed_outputs():
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.SUCCESS
    assert result.outputs == {"savings_balance": Decimal("4812.55")}
    assert result.outcome_code is None
    assert [s.step_id for s in result.steps] == [
        "open_app", "enter_member_id", "submit_search", "read_balance"]


def test_money_is_a_decimal_not_a_float():
    """A balance is money. 4812.55 has no exact binary representation."""
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    value = replay(surface, build(), {"member_id": "12345"}).outputs[
        "savings_balance"]
    assert isinstance(value, Decimal)
    assert value == Decimal("4812.55")


def test_the_chain_falls_through_to_the_anchor_and_that_is_not_drift():
    """The Member ID field is unreachable by role+name. Resolving at index 2 is
    its correct behaviour, and `recorded_index` is what stops us calling it drift."""
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"member_id": "12345"})

    typed = next(s for s in result.steps if s.step_id == "enter_member_id")
    assert typed.resolved_index == 2
    assert typed.resolved_via is Strategy.ANCHOR_RELATIVE
    assert not typed.drifted
    assert result.drifted_steps == []


def test_drift_is_reported_without_failing_the_run():
    """Give the field a real <label> association, as a vendor upgrade might. The
    step now resolves one position earlier. It still works — and it is flagged."""
    healed = screen(
        "search", "Member Search",
        controls=(
            Control(role="textbox", name="Member ID", labelled=True, anchor="Member ID"),
            Control(role="button", name="Search Member"),
        ),
    )
    surface = engine_for([healed, healed, DETAIL])
    result = replay(surface, build(), {"member_id": "12345"})

    typed = next(s for s in result.steps if s.step_id == "enter_member_id")
    assert result.status is ReplayStatus.SUCCESS
    assert typed.resolved_index == 0 and typed.recorded_index == 2
    assert typed.drifted
    assert [s.step_id for s in result.drifted_steps] == ["enter_member_id"]


# -- the ordering claim -----------------------------------------------------

def test_business_outcome_is_not_a_checkpoint_failure():
    """The claim this whole engine is built around.

    The 'no member found' screen fails the step's checkpoint AND matches an
    outcome rule. Because outcomes are checked first, the caller gets an answer
    with a code, not 'expected Member Detail, did not find it'.
    """
    not_found = screen("not_found", "No member found", "Member Search")
    surface = engine_for([SEARCH, SEARCH, not_found])
    result = replay(surface, build(), {"member_id": "99999"})

    assert result.status is ReplayStatus.BUSINESS_OUTCOME
    assert result.outcome_code == "MEMBER_NOT_FOUND"
    assert result.outcome_message == "No member exists with that ID."
    assert result.error is None
    assert result.failed_step is None
    assert result.steps[-1].checkpoint_ok is None   # never even asked


def test_business_outcome_stops_the_run_without_running_later_steps():
    not_found = screen("not_found", "No member found")
    surface = engine_for([SEARCH, SEARCH, not_found])
    result = replay(surface, build(), {"member_id": "99999"})

    assert [s.step_id for s in result.steps][-1] == "submit_search"
    assert "read_balance" not in [s.step_id for s in result.steps]
    assert result.outputs == {}


def test_needs_human_is_separate_from_failure():
    expired = screen("expired", "Session Expired", "Please sign in again")
    surface = engine_for([SEARCH, SEARCH, expired])
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert result.outcome_code == "SESSION_EXPIRED"
    assert result.failed_step == "submit_search"


def test_hard_failure_is_classified_and_named():
    broken = screen("broken", "Server Error", "Reference 500")
    surface = engine_for([SEARCH, SEARCH, broken])
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.FAILED
    assert result.outcome_code == "APP_ERROR"
    assert result.steps[-1].outcome_class is OutcomeClass.HARD_FAILURE


def test_unexplained_failure_is_not_forced_into_a_declared_outcome():
    """A screen the artifact has never seen. Guessing the nearest known code would
    tell the caller something confident and false."""
    strange = screen("strange", "Scheduled Maintenance Window 04:00-06:00")
    surface = engine_for([SEARCH, SEARCH, strange])
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.FAILED
    assert result.outcome_code is None
    assert "checkpoint failed" in (result.error or "")
    # The failure message has to be usable without opening a browser.
    assert "Scheduled Maintenance" in (result.error or "")


# -- recovery ---------------------------------------------------------------

def interstitial_rule() -> OutcomeRule:
    return OutcomeRule(
        when=Condition(kind=ConditionKind.TEXT_PRESENT, text="System Notice"),
        classify=OutcomeClass.RECOVERABLE,
        code="MAINTENANCE_NOTICE",
        message="A dismissible interstitial is covering the page.",
        recovery=Recovery(
            action=RecoveryAction.DISMISS,
            target=Target(primary=Locator(strategy=Strategy.ROLE_NAME,
                                          role="button", name="Acknowledge")),
            wait_ms=0, max_attempts=2),
    )


def test_recovery_after_a_successful_action_does_not_repeat_the_action():
    """The interstitial appears AFTER the search lands — the real behaviour of the
    target app, and the dangerous case.

    The click already committed. Dismissing the modal and then 'retrying the step'
    would submit it a second time. On a read that is merely wasteful; on the
    open-an-account step it opens two accounts. So recovery here must dismiss,
    re-observe, and carry on from where it is.
    """
    covered = screen(
        "covered", "System Notice", "Member Detail", "Savings",
        controls=(Control(role="button", name="Acknowledge"),
                  Control(role="cell", text="savings-balance", value="4,812.55")),
    )
    surface = ScriptedSurface([SEARCH, SEARCH, covered, DETAIL])
    cap = build(extra_outcomes=[interstitial_rule()])
    result = replay(surface, cap, {"member_id": "12345"})

    submit = next(s for s in result.steps if s.step_id == "submit_search")
    assert submit.recovery_attempts == 1
    assert result.status is ReplayStatus.SUCCESS
    assert result.outputs["savings_balance"] == Decimal("4812.55")

    submitted = [a for a in surface.acted
                 if a.kind is ActionKind.CLICK and a.target == search_button()]
    assert len(submitted) == 1, "a committed action must never be replayed"


def test_recovery_does_repeat_an_action_that_never_landed():
    """The mirror case: the modal was already up and blocked the click. Nothing
    committed, so the retry is both safe and necessary."""
    blocked = screen(
        "blocked", "System Notice", "Member Search",
        controls=(Control(role="textbox", anchor="Member ID"),
                  Control(role="button", name="Search Member"),
                  Control(role="button", name="Acknowledge")),
        blocks_clicks=True, clickable_anyway=("Acknowledge",),
    )
    # Navigate lands on the covered page; typing still works (the overlay only
    # eats clicks); the submit is the action that never commits.
    surface = ScriptedSurface([SEARCH, blocked, SEARCH, DETAIL])
    cap = build(extra_outcomes=[interstitial_rule()])
    result = replay(surface, cap, {"member_id": "12345"})

    submit = next(s for s in result.steps if s.step_id == "submit_search")
    assert submit.recovery_attempts == 1
    assert result.status is ReplayStatus.SUCCESS
    submitted = [a for a in surface.acted
                 if a.kind is ActionKind.CLICK and a.target == search_button()]
    assert len(submitted) == 2, "an action that failed must be retried"


def test_recovery_that_never_clears_is_bounded_and_escalates():
    """A recovery loop is worse than a failure: nobody gets paged for a run that
    is still 'in progress'. After max_attempts we stop and hand it to a person."""
    stuck = screen(
        "stuck", "System Notice",
        controls=(Control(role="button", name="Search Member"),
                  Control(role="button", name="Acknowledge")),
        blocks_clicks=True, clickable_anyway=("Acknowledge",),
    )
    surface = ScriptedSurface([SEARCH, SEARCH] + [stuck] * 20)
    cap = build(extra_outcomes=[interstitial_rule()])
    result = replay(surface, cap, {"member_id": "12345"})

    submit = next(s for s in result.steps if s.step_id == "submit_search")
    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert result.outcome_code == "MAINTENANCE_NOTICE"
    assert submit.recovery_attempts == 2          # exactly max_attempts, not more
    assert "did not clear" in (result.error or "")


def test_a_capability_level_outcome_fires_on_any_step():
    """A session does not expire only on the step someone thought to annotate.

    Declaring it once at the capability level is the alternative to repeating it
    on every step — which the duplicate-code validator rejects, and which would
    make adding a step a chance to silently lose an error class.
    """
    expired = screen("expired", "Session Expired")
    surface = ScriptedSurface([SEARCH, expired])   # dies on the very first step
    cap = build(cap_outcomes=[OutcomeRule(
        when=Condition(kind=ConditionKind.TEXT_PRESENT, text="Session Expired"),
        classify=OutcomeClass.NEEDS_HUMAN, code="SESSION_LOST",
        message="The session ended mid-flow.")])
    result = replay(surface, cap, {"member_id": "12345"})

    assert result.status is ReplayStatus.NEEDS_HUMAN
    assert result.outcome_code == "SESSION_LOST"
    assert result.failed_step == "open_app"


def test_a_step_rule_beats_a_capability_rule_on_the_same_screen():
    """Specific over generic, decided by position rather than by a score."""
    both = screen("both", "No member found", "Session Expired")
    surface = ScriptedSurface([SEARCH, SEARCH, both])
    cap = build(cap_outcomes=[OutcomeRule(
        when=Condition(kind=ConditionKind.TEXT_PRESENT, text="No member found"),
        classify=OutcomeClass.HARD_FAILURE, code="GENERIC_PROBLEM")])
    result = replay(surface, cap, {"member_id": "99999"})

    assert result.outcome_code == "MEMBER_NOT_FOUND"
    assert result.status is ReplayStatus.BUSINESS_OUTCOME


def test_duplicate_outcome_codes_are_rejected_across_both_levels():
    with pytest.raises(ValueError, match="duplicate outcome code"):
        build(cap_outcomes=[OutcomeRule(
            when=Condition(kind=ConditionKind.TEXT_PRESENT, text="anything"),
            classify=OutcomeClass.HARD_FAILURE, code="APP_ERROR")])


def test_first_matching_outcome_wins_so_order_is_readable():
    both = screen("both", "System Notice", "Server Error")
    surface = engine_for([SEARCH, SEARCH, both])
    # The interstitial rule is appended AFTER the hard-failure rule, so the
    # hard failure wins. A reviewer can predict that by reading top to bottom.
    cap = build(extra_outcomes=[interstitial_rule()])
    result = replay(surface, cap, {"member_id": "12345"})
    assert result.outcome_code == "APP_ERROR"


# -- pre-flight -------------------------------------------------------------

def test_bad_input_is_rejected_before_the_app_is_touched():
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"member_id": "abc"})

    assert result.status is ReplayStatus.REJECTED
    assert surface.acted == []          # nothing happened at all
    assert surface.observations == 0
    assert "pattern" in (result.error or "")


def test_a_typo_in_a_parameter_name_is_an_error_not_a_default():
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"membr_id": "12345"})
    assert result.status is ReplayStatus.REJECTED
    assert "unknown input" in (result.error or "")
    assert "missing required" in (result.error or "")


def test_unattended_replay_refuses_a_draft_artifact():
    """The unattended default. A DRAFT is a flow a model wrote and nobody read."""
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    unattended = Guard(Policy(allowed_origins=[ORIGIN]))   # require_approved: default
    result = replay(surface, build(status=Status.DRAFT), {"member_id": "12345"}, unattended)

    assert result.status is ReplayStatus.BLOCKED
    assert "approved artifacts only" in (result.error or "")
    assert surface.acted == []
    assert [g.rule for g in result.gates] == ["artifact-status"]


def test_no_guard_at_all_means_no_reach():
    """Forgetting to configure a policy must not produce an ungoverned run.

    A guardrail that fails open is a comment. This one denies, says which control
    denied it, and touches nothing.
    """
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = ReplayEngine(surface, NO_WAIT).run(build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.BLOCKED
    assert surface.acted == []
    assert result.gates[0].rule == "origin-allowlist"


def test_a_web_capability_will_not_run_on_another_surface():
    surface = engine_for([SEARCH])
    surface.surface_id = "win32"
    result = replay(surface, build(), {"member_id": "12345"})
    assert result.status is ReplayStatus.REJECTED
    assert surface.acted == []


@pytest.mark.parametrize("value,ok", [("12345", True), ("1234", False),
                                      ("abcde", False), ("123456", False)])
def test_validate_inputs_is_usable_on_its_own(value, ok):
    assert (validate_inputs(build(), {"member_id": value}) == []) is ok


# -- the overall success assertion -----------------------------------------

def test_success_condition_catches_plausible_but_wrong():
    """Every checkpoint passes, every step runs, and we are on the wrong page.
    The read step has no checkpoint, so only the success condition can catch this."""
    wrong = screen("wrong", "Member Search",
                   controls=(Control(role="cell", text="savings-balance", value="0.00"),))
    surface = ScriptedSurface([SEARCH, SEARCH, DETAIL, wrong])
    # A session redirect fires right after the last read: everything the artifact
    # asserted was true when it was asserted, and we still ended up elsewhere.
    surface.router = lambda i, a, s: i + 1 if a.kind is not ActionKind.TYPE else i
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.FAILED
    assert "success condition failed" in (result.error or "")


def test_a_required_output_that_cannot_be_read_fails_the_run():
    """Returning a null the caller treats as an answer is the worst option here."""
    empty = screen("detail", "Member Detail",
                   controls=(Control(role="cell", text="savings-balance", value=""),))
    surface = engine_for([SEARCH, SEARCH, empty])
    result = replay(surface, build(), {"member_id": "12345"})

    assert result.status is ReplayStatus.FAILED
    assert "extraction failed" in (result.error or "")
    assert result.failed_step == "read_balance"


# -- redaction --------------------------------------------------------------

def test_a_pii_input_never_appears_in_the_trace():
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"member_id": "12345"})

    assert "12345" not in result.model_dump_json()
    typed = next(s for s in result.steps if s.step_id == "enter_member_id")
    assert typed.value_sent == "<member_id>"
    # ...but it was really sent to the surface.
    assert any(a.value == "12345" for a in surface.acted)


def test_a_pii_output_is_masked_in_the_trace_but_returned_to_the_caller():
    cap = build()
    cap.outputs[0].sensitivity = Sensitivity.PII
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, cap, {"member_id": "12345"})

    assert result.outputs["savings_balance"] == Decimal("4812.55")
    read = next(s for s in result.steps if s.step_id == "read_balance")
    assert read.extracted == "<savings_balance>"


# -- the contract itself ----------------------------------------------------

def test_the_result_round_trips_as_json():
    """The result is a deliverable — it goes into /evidence. If it cannot be
    serialised, the evidence is a screenshot of a terminal."""
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    result = replay(surface, build(), {"member_id": "12345"})
    assert ReplayResult.model_validate_json(result.model_dump_json()).status is ReplayStatus.SUCCESS


def test_every_run_records_that_no_model_was_used():
    surface = engine_for([SEARCH, SEARCH, DETAIL])
    for inputs in ({"member_id": "12345"}, {"member_id": "bad"}):
        assert replay(surface, build(), inputs).used_model is False
