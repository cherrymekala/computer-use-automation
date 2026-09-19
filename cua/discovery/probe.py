"""Discovering what can go wrong, on purpose.

A happy-path recording has no error handling in it, because nothing went wrong.
That is not a flaw in our approach — it is the state of the art. Across RPA
practice, exception paths are hand-written Try/Catch blocks and a global handler;
recording a process captures the happy path and *"automatically discovering all
exception paths during workflow recording remains a limitation"*.

So this module goes looking. It replays the recorded flow deliberately broken —
once per condition — and asks the model one narrow question about the screen it
lands on: **what kind of thing is this?** The answer becomes a candidate
`OutcomeRule`.

Two properties that make this safe to do at all:

1.  **The model classifies; it does not act.** Its entire contribution here is one
    label and one code, against a screen the harness navigated to. There is no
    exploration, so there is nothing to wander into.
2.  **Every rule is a PROPOSAL.** It lands in a DRAFT artifact for review, like
    the steps do. A model that could silently promote its own hard failures to
    business outcomes would be a system that reports success while broken.

The `text_present` marker for each rule is chosen by CODE, not by the model: it is
the marker that appeared on the failing screen and appears on NO screen from the
happy path. A rule keyed on text that is present in both would fire on a
successful run, which is a worse failure than having no rule at all.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from ..artifact.models import (
    Capability,
    Condition,
    ConditionKind,
    OutcomeClass,
    OutcomeRule,
)
from ..replay.engine import ReplayConfig, ReplayEngine
from ..replay.result import ReplayStatus
from ..safety.policy import Guard
from ..surface.base import Surface
from .model import ModelClient, ModelRefusal, SupportsClassification, Turn

#: Markers that describe the application rather than the situation. Keying a rule
#: on one of these would match every screen in the product.
_CHROME = re.compile(r"meridian|core banking|back office|v\d|^\W*$", re.I)

#: A parameter reference, for measuring how much LITERAL text a marker has.
_PARAM = re.compile(r"\$\{inputs\.[a-z_][a-z0-9_]*\}")


@dataclass(frozen=True)
class Scenario:
    """One way to make the flow go wrong, and how to arrange it."""
    name: str
    arrange: Callable[[], None]
    """Set the world up — inject a condition, or nothing at all for the
    data-driven kind."""
    inputs: dict | None = None
    """Alternative inputs, for scenarios that need no injection hook. These are
    the ones that work against an application we do not control."""
    note: str = ""


@dataclass
class ProbeResult:
    scenario: str
    status: ReplayStatus
    rule: OutcomeRule | None = None
    marker: str | None = None
    skipped: str | None = None
    model_said: str = ""


@dataclass
class ProbeReport:
    results: list[ProbeResult] = field(default_factory=list)

    @property
    def rules(self) -> list[OutcomeRule]:
        seen: set[str] = set()
        out: list[OutcomeRule] = []
        for r in self.results:
            if r.rule and r.rule.code not in seen:
                seen.add(r.rule.code)
                out.append(r.rule)
        return out

    def summary(self) -> str:
        lines = [f"probed {len(self.results)} scenario(s), "
                 f"{len(self.rules)} outcome rule(s) proposed"]
        for r in self.results:
            if r.rule:
                lines.append(f"  {r.scenario:<28} {r.status.value:<17} "
                             f"-> {r.rule.classify.value:<16} {r.rule.code}")
                lines.append(f"  {'':<28} {r.rule.when.kind.value} {r.marker!r}")
            else:
                lines.append(f"  {r.scenario:<28} {r.status.value:<17} "
                             f"-- {r.skipped}")
        return "\n".join(lines)


CLASSIFY_PROMPT = """\
An automation was running a recorded flow and did not reach the end. Below is the
screen it stopped on.

Classify what KIND of situation this is. This is the distinction that matters:

  business_outcome  A legitimate ANSWER the caller asked for. "No such member",
                    "access restricted", "no account of that type". Nothing is
                    broken; retrying cannot change it. This is the one people get
                    wrong — they call it an error because the flow did not finish.
  recoverable       A nuisance the automation can clear itself and carry on —
                    a dismissible notice, an interstitial, a transient wait.
  needs_human       A person could fix this in the live session: an expired
                    login, an unexpected approval prompt.
  hard_failure      The application itself failed. Nobody can fix it in-session.

Reply with the `classify_outcome` tool. The `code` is what a calling program will
branch on, so make it stable and specific: MEMBER_NOT_FOUND, not ERROR.
"""

CLASSIFY_TOOL = {
    "name": "classify_outcome",
    "description": "Say what kind of situation the screen shows.",
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "classify": {
                "type": "string",
                "enum": ["business_outcome", "recoverable", "needs_human",
                         "hard_failure"],
            },
            "code": {
                "type": "string",
                "description": "SHOUTY_SNAKE_CASE, stable, specific.",
            },
            "message": {
                "type": "string",
                "description": "One line for an operator or a calling agent.",
            },
        },
        "required": ["classify", "code", "message"],
    },
}


class OutcomeProber:
    """Replays a capability deliberately broken, and classifies where it lands."""

    def __init__(self, surface: Surface, model: ModelClient, guard: Guard,
                 config: ReplayConfig | None = None) -> None:
        self.surface = surface
        self.model = model
        self.guard = guard
        self.config = config or ReplayConfig(settle_ms=350)

    def probe(self, cap: Capability, happy_inputs: dict,
              scenarios: list[Scenario]) -> ProbeReport:
        """Two phases, and the split is the whole design.

        FIRST look at every scenario — replay it broken, capture what is on the
        screen, and ask the model what kind of situation it is. THEN choose the
        marker each rule keys on, knowing what every OTHER scenario looks like.

        Doing it in one pass is what I tried first, and it produces rules that
        look right and are not: the best marker for "no savings account", judged
        against the happy path alone, was the member's name. It distinguished
        that screen perfectly — and matched nothing else, including the screens
        it needed to be told apart from.
        """
        engine = ReplayEngine(self.surface, self.config, self.guard)
        report = ProbeReport()

        baseline = self._markers_of(engine, cap, happy_inputs)
        seen: list[tuple[Scenario, ReplayStatus, set[str], dict | None, str]] = []

        for scenario in scenarios:
            scenario.arrange()
            result = engine.run(cap, scenario.inputs or happy_inputs)
            if result.status is ReplayStatus.SUCCESS:
                seen.append((scenario, result.status, set(), None, ""))
                continue
            scope = self._scope_of(cap, result.failed_step)
            obs = self.surface.observe(scope)
            # Readables are per-record FIELDS by construction — a label and this
            # record's value for it. Excluded from marker candidates because a
            # rule keyed on one describes a customer, not a situation.
            record = {_norm(v) for _, v in obs.readables} | {
                _norm(k) for k, _ in obs.readables if any(c.isdigit() for c in k)}
            markers = {_norm(m) for m in obs.markers} - record
            try:
                args = self._ask(obs.render())
            except ModelRefusal as exc:
                seen.append((scenario, result.status, markers, None, str(exc)))
                continue
            seen.append((scenario, result.status, markers, args, scope))

        for scenario, status, markers, args, scope in seen:
            if args is None:
                report.results.append(ProbeResult(
                    scenario=scenario.name, status=status,
                    skipped=(scope or "the flow completed; nothing went wrong "
                                      "to classify")))
                continue

            others = [m for s, _, m, a, _ in seen
                      if s.name != scenario.name and (m or a is not None)]
            marker, kind = self._choose_marker(
                markers, baseline, others, scenario.inputs or happy_inputs)
            if marker is None:
                report.results.append(ProbeResult(
                    scenario=scenario.name, status=status,
                    skipped="nothing on this screen tells it apart from every "
                            "other screen we saw, so no rule could be specific"))
                continue

            report.results.append(ProbeResult(
                scenario=scenario.name, status=status, marker=marker,
                rule=self._rule(args, marker, scope, kind,
                                scenario.inputs or happy_inputs),
                model_said=args.get("message", "")))
        return report

    # -- the pieces ---------------------------------------------------------

    @staticmethod
    def _choose_marker(markers: set[str], baseline: set[str],
                       others: list[set[str]], inputs: dict
                       ) -> tuple[str | None, ConditionKind]:
        """A marker that fires HERE and on nothing else we have seen.

        This replaced a pile of heuristics — reject the member's name, reject the
        bare parameter, demand eight characters of literal text — each of which
        was added after the previous one produced a confidently wrong rule. The
        heuristics were guessing at "is this specific to the situation or to the
        record?" from one screen. Comparing against every other screen answers it
        instead of guessing, and needs no thresholds.

        Input values are still parameterised, for two reasons that survive: a
        marker containing 99999 only ever fires for member 99999, and a marker
        containing a member id is PII in a committed file.
        """
        values = {str(v) for v in inputs.values() if str(v)}

        present = []
        for raw in markers:
            if _CHROME.search(raw) or not 3 <= len(raw) <= 80:
                continue
            if raw in baseline or any(raw in other for other in others):
                continue
            present.append(raw)
        if present:
            present.sort(key=len, reverse=True)
            text = present[0]
            for value in values:
                text = text.replace(value.casefold(),
                                    "${inputs." + _name_of(inputs, value) + "}")
            return text, ConditionKind.TEXT_PRESENT

        # Nothing present is unique. Is the SITUATION an absence? A member with no
        # savings account is defined by the row that is not there.
        #
        # But an absence is only meaningful RELATIVE TO ALTERNATIVES. With no other
        # scenario to compare against, the best absence available is always "we
        # did not reach the final page" — the negation of the success condition,
        # which is true of every failure and therefore distinguishes none of them.
        # So this branch refuses to answer unless it has something to compare to.
        comparable = [o for o in others if o]
        if not comparable:
            return None, ConditionKind.TEXT_PRESENT
        absent = [m for m in baseline
                  if m not in markers and not _CHROME.search(m)
                  and 3 <= len(m) <= 40
                  # ...and it has to be absent HERE and present everywhere else,
                  # or it describes the happy path's record rather than this
                  # situation. "Dana Whitfield" is absent from every other screen.
                  and all(m in other for other in comparable)]
        absent.sort(key=len, reverse=True)
        return (absent[0], ConditionKind.TEXT_ABSENT) if absent else (
            None, ConditionKind.TEXT_PRESENT)

    # A condition defined by an ABSENCE is the hard case, and one example is not
    # enough to find it. "This member has no savings account" looks, from a single
    # screen, exactly like "this is Marcus Ilenko's page" — both are true, and only
    # one is the situation. Telling them apart needs the same scenario run against
    # two different records, keeping only what they share.

    def _markers_of(self, engine: ReplayEngine, cap: Capability,
                    inputs: dict) -> set[str]:
        """Every marker seen DURING a successful run, normalised.

        "During" is the whole point, and getting it wrong is subtle. Observing
        after the run finishes only ever sees the last page — so "Member Search",
        which every happy run passes through, was absent from the baseline, and a
        rule keyed on it was accepted. It would have fired on every successful
        run. Caught by a test, not by reading the code.

        So the surface is wrapped for this one run and every observation the
        engine makes is collected.
        """
        spy = _Watcher(self.surface)
        result = ReplayEngine(spy, self.config, self.guard).run(cap, inputs)
        if result.status is not ReplayStatus.SUCCESS:
            # A baseline from a failing run is worse than none: it would teach us
            # that the failure's own markers are normal.
            return set()
        return spy.markers

    def _ask(self, screen: str) -> dict:
        if not isinstance(self.model, SupportsClassification):
            raise ModelRefusal("this model client cannot classify")
        return self.model.classify(CLASSIFY_PROMPT, CLASSIFY_TOOL,
                                   Turn(goal="classify this screen",
                                        observation=screen))

    @staticmethod
    def _rule(args: dict, marker: str, scope: str, kind: ConditionKind,
              inputs: dict) -> OutcomeRule:
        """Build the rule, parameterising the model's prose.

        The third time this lesson turned up, and the first time it landed in the
        ARTIFACT rather than a log: asked for an operator message, the model wrote
        "no member exists with ID 99999". Committed, that is both a value in a
        file that should be generic and an identifier in a file that should not
        carry one.

        The rule that emerged from all three: **any model-authored text reaching
        a committed file is parameterised or redacted, without exception.**
        """
        classify = OutcomeClass(args["classify"])
        message = args.get("message") or ""
        for name, value in inputs.items():
            if str(value):
                message = message.replace(str(value), "${inputs." + name + "}")
        if classify is OutcomeClass.RECOVERABLE:
            # A RECOVERABLE rule must declare HOW to recover, and we discovered a
            # diagnosis, not a recovery. Downgraded: stopping for a person is
            # always safe, and writing an unverified recovery into an artifact is
            # the opposite of what this system is for.
            classify = OutcomeClass.NEEDS_HUMAN
            message += (" (the model called this recoverable; no recovery was "
                        "discovered, so it is proposed as needs_human for a "
                        "reviewer to decide)")
        return OutcomeRule(
            when=Condition(kind=kind, text=marker, scope=scope),
            classify=classify,
            code=args["code"].strip().upper().replace(" ", "_"),
            message=message.strip() or None)

    @staticmethod
    def _scope_of(cap: Capability, step_id: str | None) -> str:
        """Where the capability actually works, not where it nominally starts.

        A BUSINESS_OUTCOME sets no `failed_step` — nothing failed — so there is
        often no step to ask. Falling back to the first step is wrong when that
        step is a navigate with no target: the scope becomes "main", which for
        this app is the empty outer shell, and the probe observes a page with
        nothing on it. The last step that names a scope is the better answer,
        because it is the furthest into the flow we ever get.
        """
        step = next((s for s in cap.steps if s.id == step_id), None)
        if step and step.target:
            return step.target.scope
        scoped = [s.target.scope for s in cap.steps if s.target]
        return scoped[-1] if scoped else "main"


class _Watcher:
    """A Surface that passes everything through and remembers what it saw.

    Delegating rather than subclassing, so it works for any Surface — including
    the desktop one that does not exist yet.
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self.markers: set[str] = set()
        self.surface_id = getattr(inner, "surface_id", "unknown")

    def observe(self, scope: str = "main"):
        obs = self._inner.observe(scope)
        self.markers |= {_norm(m) for m in obs.markers}
        return obs

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _name_of(inputs: dict, value: str) -> str:
    return next((k for k, v in inputs.items() if str(v) == value), "unknown")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().casefold()
