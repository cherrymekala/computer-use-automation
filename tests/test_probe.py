"""Adversarial outcome discovery.

The interesting behaviour is marker SELECTION, not the model call: which text a
rule keys on decides whether it fires on the right screen, every screen, or one
customer's screen. All three of those happened during development, and each one
is a test here.
"""
from __future__ import annotations

from cua.artifact.models import ConditionKind, OutcomeClass
from cua.discovery.probe import OutcomeProber, Scenario
from cua.replay.engine import ReplayConfig
from cua.replay.result import ReplayStatus
from cua.safety.policy import Guard, Policy
from tests.fakes import Control, ScriptedSurface, screen
from tests.test_escalation import DETAIL, EXPIRED, ORIGIN, SEARCH, capability

NO_WAIT = ReplayConfig(settle_ms=0)


class FakeClassifier:
    """A model that classifies. Its answers are fixed; the marker choice is not,
    and the marker choice is what is under test."""

    surface_of_origin = "fake-classifier"

    def __init__(self, answers: list[dict]) -> None:
        self.answers = answers
        self.seen: list[str] = []

    def decide(self, turn):          # part of ModelClient, unused here
        raise NotImplementedError

    def classify(self, prompt, tool, turn) -> dict:
        self.seen.append(turn.observation)
        return self.answers[min(len(self.seen) - 1, len(self.answers) - 1)]


def guard() -> Guard:
    return Guard(Policy(allowed_origins=[ORIGIN], require_approved_artifact=False))


def prober(surface, answers):
    return OutcomeProber(surface, FakeClassifier(answers), guard(), NO_WAIT)


def no_outcomes():
    """The capability as DISCOVERY leaves it: no outcome rules at all. That is
    the state the prober exists to fix."""
    return capability().model_copy(update={"outcomes": []})


def searchable(name: str):
    return screen(name, "Member Search",
                  controls=(Control(role="button", name="Search Member"),),
                  location=f"{ORIGIN}/app")


def two_paths(bad_screen):
    """A happy path and a broken one, in one script.

    The prober establishes its baseline by running the flow successfully first,
    so the surface has to be able to do BOTH — and the scenario's `arrange` is
    what switches branches, exactly as an injection would.
    """
    return ScriptedSurface([
        searchable("happy_a"), searchable("happy_b"), DETAIL,
        searchable("bad_a"), searchable("bad_b"), bad_screen,
    ])


EXPIRED_ANSWER = {"classify": "needs_human", "code": "SESSION_EXPIRED",
                  "message": "Someone can sign back in."}


def test_a_rule_is_proposed_for_a_screen_the_happy_path_never_shows():
    surface = two_paths(EXPIRED)
    report = prober(surface, [EXPIRED_ANSWER]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("expiry", lambda: surface.goto("bad_a"))])

    assert len(report.rules) == 1
    rule = report.rules[0]
    assert rule.code == "SESSION_EXPIRED"
    assert rule.classify is OutcomeClass.NEEDS_HUMAN
    assert rule.when.kind is ConditionKind.TEXT_PRESENT
    assert "session expired" in rule.when.text


def test_a_marker_the_happy_path_also_shows_is_never_chosen():
    """The failure that matters most: a rule keyed on text common to both fires on
    every successful run, reporting a business outcome for a flow that worked."""
    lookalike = screen("lookalike", "Member Search", location=f"{ORIGIN}/app")
    surface = two_paths(lookalike)
    report = prober(surface, [EXPIRED_ANSWER]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("lookalike", lambda: surface.goto("bad_a"))])

    assert report.rules == []
    assert "tells it apart" in report.results[0].skipped


def test_an_absence_rule_needs_something_to_compare_against():
    """With one scenario, the best absence available is always "we did not reach
    the last page" — the negation of the success condition, true of every failure
    and so a description of none of them."""
    blank = screen("blank", "Something Else Entirely", location=f"{ORIGIN}/app")
    surface = two_paths(blank)
    report = prober(surface, [EXPIRED_ANSWER]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("odd", lambda: surface.goto("bad_a"))])

    # It CAN key on the new text, because that is present and unique.
    assert report.rules and "something else" in report.rules[0].when.text


def test_a_marker_that_names_the_record_is_never_chosen():
    """'Marcus Ilenko' distinguishes that screen perfectly and describes a
    customer, not a situation. A real probe run proposed exactly this."""
    other_member = screen("other", "Member Detail",
                          controls=(Control(role="cell", anchor="Member Name",
                                            value="Marcus Ilenko"),),
                          location=f"{ORIGIN}/members/22222")
    surface = two_paths(other_member)
    report = prober(surface, [EXPIRED_ANSWER]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("other member", lambda: surface.goto("bad_a"))])

    assert all("Marcus" not in (r.marker or "") for r in report.results)


def test_a_scenario_that_does_not_fail_proposes_nothing():
    surface = two_paths(DETAIL)
    report = prober(surface, [EXPIRED_ANSWER]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("all fine", lambda: surface.goto("bad_a"))])

    assert report.rules == []
    assert "nothing went wrong" in report.results[0].skipped


def test_a_recoverable_verdict_is_downgraded_because_no_recovery_was_found():
    """A RECOVERABLE rule must declare HOW to recover. We discovered a diagnosis,
    not a recovery — so it is proposed as needs_human for a reviewer."""
    surface = two_paths(EXPIRED)
    report = prober(surface, [{"classify": "recoverable", "code": "NOTICE",
                               "message": "A banner is up."}]).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("notice", lambda: surface.goto("bad_a"))])

    assert report.rules[0].classify is OutcomeClass.NEEDS_HUMAN
    assert "no recovery was discovered" in report.rules[0].message


def test_a_model_that_cannot_classify_is_not_a_crash():
    class DecideOnly:
        surface_of_origin = "decide-only"
        def decide(self, turn): raise NotImplementedError

    surface = two_paths(EXPIRED)
    report = OutcomeProber(surface, DecideOnly(), guard(), NO_WAIT).probe(
        no_outcomes(), {"member_id": "12345"},
        [Scenario("expiry", lambda: surface.goto("bad_a"))])

    assert report.rules == []
    assert "cannot classify" in report.results[0].skipped
