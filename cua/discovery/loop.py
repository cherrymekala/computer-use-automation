"""The discovery loop: observe, decide, act — once, so replay never has to.

This is the only place in the system where a model runs. Everything it produces
is passed through the recorder, which verifies it against the live application
before it becomes an artifact. The division is the point:

    the MODEL decides   which control, which verb, what to type, when it is done
    the CODE decides    how that control is identified, whether the locator
                        survives, whether the checkpoint is true, whether the
                        action is allowed, and what gets written down

So a worse model produces a shorter or failed discovery — never a worse artifact.
That property is what makes it reasonable to let a model author automation that a
bank will later run unattended.

One more division, **the model discovers the PATH, not the CONTRACT.**
The caller declares the capability's id, inputs and outputs; the model finds the
route through the UI. Letting a model invent the input/output contract means the
contract changes every time you re-record, and the contract is the thing callers
depend on.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..artifact.models import (
    AppBinding,
    Capability,
    Condition,
    ConditionKind,
    InputParam,
    OutputField,
    Provenance,
    RiskClass,
    Status,
    Step,
)
from ..intervention import InterventionKind, InterventionRequest
from ..safety.approval import ApprovalRequest
from ..safety.policy import Guard, Policy
from ..safety.redaction import Redactor
from ..surface.base import Surface
from ..surface.types import (
    READABLE_REF,
    Action,
    ActionKind,
    Locator,
    Observation,
    Strategy,
    Target,
)
from .model import Decision, ModelClient, ModelRefusal, Turn, Verb
from .recorder import Recorder, escalate_risk


@dataclass(frozen=True)
class CapabilitySpec:
    """What the caller declares. The model fills in the steps between these.

    `values` are the concrete inputs used for this one discovery run — the member
    id actually typed. They are what lets the recorder parameterise: the artifact
    says `${inputs.member_id}`, not `12345`.
    """
    id: str
    name: str
    description: str
    app: AppBinding
    inputs: list[InputParam] = field(default_factory=list)
    outputs: list[OutputField] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DiscoveryConfig:
    max_steps: int = 25
    """A ceiling on model turns. Discovery that needs 25 actions to find a 6-step
    flow has not found it — it is wandering, and wandering on a live application
    is how an exploratory run does something memorable."""

    repeat_limit: int = 2
    """Identical decisions in a row before we call it stuck. Two is deliberate:
    one repeat is often a legitimate retry after a transient miss; three is a
    model that cannot see why it is not progressing."""

    settle_ms: int = 350
    scope: str = "main"


@dataclass
class TranscriptEntry:
    """One turn, kept whole. The transcript is a deliverable, not a debug log —
    it is how a reviewer answers "why does this artifact contain this step?".

    And because it is a deliverable, **every field here is redacted**. That is
    easy to miss: `observation` is a rendering of a page showing a member's name,
    id and balances, and `decision` quotes exactly what was typed. The model sees
    the unredacted versions, because it has to; what gets written down does not.
    """
    n: int
    observation: str
    decision: str
    reasoning: str
    outcome: str
    note: str | None = None


@dataclass
class DiscoveryRun:
    run_id: str
    goal: str
    ok: bool = False
    capability: Capability | None = None
    transcript: list[TranscriptEntry] = field(default_factory=list)
    intervention: InterventionRequest | None = None
    error: str | None = None
    model: str = ""
    turns_used: int = 0
    duration_ms: float = 0.0

    def summary(self) -> str:
        head = (f"discovery {self.run_id} [{'OK' if self.ok else 'INCOMPLETE'}] "
                f"{self.turns_used} turns, {self.duration_ms:.0f}ms, model={self.model}")
        lines = [head, f"  goal: {self.goal}"]
        for e in self.transcript:
            lines.append(f"  {e.n:>2}. {e.decision:<44} {e.outcome}")
            if e.note:
                lines.append(f"      note: {e.note}")
        if self.capability:
            lines.append("")
            lines.append(self.capability.summary())
        if self.intervention:
            lines.append("")
            lines.append(self.intervention.render())
        if self.error:
            lines.append(f"  error: {self.error}")
        return "\n".join(lines)


class DiscoveryLoop:
    def __init__(self, surface: Surface, model: ModelClient,
                 guard: Guard | None = None,
                 config: DiscoveryConfig | None = None) -> None:
        self.surface = surface
        self.model = model
        self.config = config or DiscoveryConfig()
        # Discovery explores a LIVE application, so it is gated exactly like
        # replay. Same fail-closed default: no guard means no reach.
        self.guard = guard or Guard(Policy(allowed_origins=[]))

    # -- the loop -----------------------------------------------------------

    def run(self, goal: str, spec: CapabilitySpec) -> DiscoveryRun:
        started = time.perf_counter()
        run = DiscoveryRun(run_id=f"discover-{uuid.uuid4().hex[:10]}", goal=goal,
                           model=getattr(self.model, "surface_of_origin", "unknown"))
        scope = self.config.scope
        recorder = Recorder(surface=self.surface, inputs=dict(spec.values),
                            output_types={o.name: o.type for o in spec.outputs})
        redact = Redactor.for_run(
            Capability(id=spec.id, name=spec.name, description=spec.description,
                       app=spec.app, inputs=spec.inputs, outputs=[],
                       steps=[_placeholder_step()],
                       success=Condition(kind=ConditionKind.TEXT_PRESENT, text="x")),
            spec.values)
        # The raw goal goes to the model (it needs "member 12345" to know what to
        # type); the goal we persist and print does not.
        run.goal = redact.text(goal) or goal

        # Origins only: discovery cannot be asked for an APPROVED artifact,
        # because producing the artifact is what it is doing.
        admission = self.guard.admit_origins(_probe_capability(spec))
        if not admission.allowed:
            run.error = f"blocked by {admission.rule}: {admission.reason}"
            return _finish(run, started)

        steps: list[Step] = []
        history: list[str] = []
        note: str | None = None
        last_signature: str | None = None
        repeats = 0
        success_text: str | None = None

        for n in range(1, self.config.max_steps + 1):
            run.turns_used = n
            obs = self.surface.observe(scope)
            turn = Turn(goal=goal, observation=obs.render(),
                        history=tuple(history), note=note)
            note = None

            try:
                decision = self.model.decide(turn)
            except ModelRefusal as exc:
                run.intervention = self._stuck(
                    run, obs, InterventionKind.UNKNOWN_STATE,
                    "the model could not decide what to do next", str(exc), redact)
                return _finish(run, started)

            signature = f"{decision.verb.value}|{decision.ref}|{decision.value}"
            repeats = repeats + 1 if signature == last_signature else 0
            last_signature = signature
            if repeats >= self.config.repeat_limit:
                run.intervention = self._stuck(
                    run, obs, InterventionKind.STUCK,
                    "discovery repeated the same action without progressing",
                    f"{decision.describe()} chosen {repeats + 1} times in a row",
                    redact)
                return _finish(run, started)

            if decision.verb is Verb.FINISH:
                success_text = decision.expect_text
                run.transcript.append(_entry(
                    redact, n=n, observation=obs.render(), decision="finish",
                    reasoning=decision.reasoning,
                    outcome=decision.done_reason or "model reports the goal is met",
                    observed=_observed_values(obs)))
                break

            entry, recorded, note = self._one_action(
                n, decision, obs, scope, recorder, spec, redact, run)
            run.transcript.append(entry)
            if run.intervention is not None:
                return _finish(run, started)
            if recorded is not None:
                steps.append(recorded.step)
                history.append(f"{n}. {decision.describe()} -> {entry.outcome}")  # raw: model-facing
            else:
                history.append(f"{n}. {decision.describe()} -> REJECTED: {note}")
        else:
            run.intervention = self._stuck(
                run, self.surface.observe(scope), InterventionKind.STUCK,
                "discovery ran out of steps before reaching the goal",
                f"budget of {self.config.max_steps} model turns exhausted", redact)
            return _finish(run, started)

        run.capability, run.error = self._assemble(
            spec, steps, success_text, scope, run, redact)
        run.ok = run.capability is not None
        return _finish(run, started)

    # -- one action ---------------------------------------------------------

    def _one_action(self, n: int, decision: Decision, obs: Observation, scope: str,
                    recorder: Recorder, spec: CapabilitySpec, redact: Redactor,
                    run: DiscoveryRun):
        kind = decision.verb.action_kind
        assert kind is not None   # FINISH handled by the caller

        # A ref is either a control ("textbox#0") or a readable value
        # ("value:Savings"). Keeping them in separate namespaces means a model
        # cannot point at a control where only a value makes sense.
        readable_label = (decision.ref[len(READABLE_REF):]
                          if decision.ref and decision.ref.startswith(READABLE_REF)
                          else None)
        element = obs.by_ref(decision.ref) if decision.ref and not readable_label else None

        if readable_label is not None and obs.readable(readable_label) is None:
            note = (f"there is no readable value labelled {readable_label!r}; "
                    f"choose one of the READABLE VALUES listed")
            return (_entry(redact, n=n, observation=obs.render(),
                                    decision=decision.describe(),
                                    reasoning=decision.reasoning,
                                    outcome="REJECTED", note=note,
                                    observed=_observed_values(obs)), None, note)

        if kind is not ActionKind.NAVIGATE and element is None and readable_label is None:
            # Feedback, not failure. Telling the model exactly why its choice was
            # refused is what turns a stuck loop into a corrected one; silently
            # retrying the same prompt is what makes one spin.
            note = (f"there is no control {decision.ref!r} in the current "
                    f"observation; choose one of the refs listed")
            return (_entry(redact, n=n, observation=obs.render(),
                                    decision=decision.describe(),
                                    reasoning=decision.reasoning,
                                    outcome="REJECTED", note=note,
                                    observed=_observed_values(obs)), None, note)

        # The gate is evaluated on the ESCALATED risk, not the model's claim —
        # otherwise a model that says "safe" about an Open Account button walks
        # straight through the control designed to stop exactly that.
        risk, _ = escalate_risk(decision.risk, element)
        if risk is RiskClass.IRREVERSIBLE:
            gate = self.guard.check_step(
                _in_flight_capability(spec), _gate_step(n, decision, risk),
                ApprovalRequest(
                    run_id=run.run_id,
                    capability_id=spec.id,
                    # "discovery", never a semver, so a discovery-time approval
                    # can never be mistaken for approval of the finished
                    # capability. And the run id is deliberately NOT in the scope:
                    # it is random, so a scope containing it could never be
                    # pre-approved by anyone. (It was, until a test tried.)
                    capability_version="discovery",
                    step_id=f"step_{n}",
                    step_description=decision.reasoning or decision.describe(),
                    inputs=redact.summarise_inputs(recorder.inputs)))
            if not gate.allowed:
                run.intervention = InterventionRequest(
                    kind=InterventionKind.APPROVAL, run_id=run.run_id,
                    summary="discovery reached an irreversible action",
                    detail=f"{decision.describe()} — {gate.reason}",
                    asked_of_human="approve this action to let discovery record it, "
                                   "or reject it and the capability stops here",
                    step_id=f"step_{n}", location=obs.location,
                    visible_text=[redact.text(m) or "" for m in obs.markers[:6]])
                return (_entry(redact, n=n, observation=obs.render(),
                                        decision=decision.describe(),
                                        reasoning=decision.reasoning,
                                        outcome="BLOCKED", note=gate.reason,
                                        observed=_observed_values(obs)), None, None)

        # Build the locator BEFORE acting, for two reasons. The control is still
        # on screen — after a click it may not exist at all. And if no durable
        # locator reaches it, we must not perform the action either: doing
        # something we cannot record changes the application's state for nothing
        # and leaves discovery describing a flow it did not take.
        target = None
        if readable_label is not None:
            target = recorder.build_readable_target(readable_label, scope)
            if target is None:
                note = (f"the value labelled {readable_label!r} is visible but could "
                        f"not be located uniquely, so it cannot be read reproducibly")
                return (_entry(redact, n=n, observation=obs.render(),
                                        decision=decision.describe(),
                                        reasoning=decision.reasoning,
                                        outcome="NOT RECORDABLE", note=note,
                                        observed=_observed_values(obs)),
                        None, note)
        elif kind is not ActionKind.NAVIGATE:
            assert element is not None
            target = recorder.build_target(element, scope)
            if target is None:
                note = (f"no durable locator reaches {element.describe()} — it has "
                        f"no accessible name, no usable anchor and no stable "
                        f"attribute, so this step could never be replayed; the "
                        f"action was NOT performed")
                return (_entry(redact, n=n, observation=obs.render(),
                                        decision=decision.describe(),
                                        reasoning=decision.reasoning,
                                        outcome="NOT RECORDABLE", note=note,
                                        observed=_observed_values(obs)),
                        None, note)

        value = decision.value
        result = self.surface.act(Action(kind=kind, target=target, value=value))
        if self.config.settle_ms:
            time.sleep(self.config.settle_ms / 1000)
        after = self.surface.observe(scope)

        if not result.ok:
            note = redact.text(result.error) or "the action failed"
            return (_entry(redact, n=n, observation=obs.render(),
                                    decision=decision.describe(),
                                    reasoning=decision.reasoning,
                                    outcome="FAILED", note=note,
                                    observed=_observed_values(obs)), None, note)

        recorded = recorder.record(
            step_id=_step_id(decision, n), description=decision.reasoning or decision.describe(),
            action=kind, element=element, target=target, scope=scope, value=value,
            risk=decision.risk, expect=decision.expect_text, after=after,
            output_name=decision.output_name)

        outcome = "ok"
        if result.read_value:
            outcome = f"ok read={redact.text(result.read_value)!r}"
        return (_entry(redact, n=n, observation=obs.render(),
                       decision=decision.describe(),
                       reasoning=decision.reasoning,
                       outcome=outcome, note=recorded.note,
                       observed=_observed_values(after)),
                recorded, recorded.note)

    # -- assembly -----------------------------------------------------------

    def _assemble(self, spec: CapabilitySpec, steps: list[Step],
                  success_text: str | None, scope: str, run: DiscoveryRun,
                  redact: Redactor) -> tuple[Capability | None, str | None]:
        if not steps:
            return None, "discovery finished without recording any step"

        success = self._success_condition(success_text, steps, scope)
        if success is None:
            return None, ("no success condition could be established — the model "
                          "proposed none and no step recorded a checkpoint")

        try:
            cap = Capability(
                id=spec.id, name=spec.name, description=spec.description,
                status=Status.DRAFT,   # never APPROVED: a model wrote it
                app=spec.app, inputs=spec.inputs, outputs=spec.outputs,
                steps=steps, success=success,
                provenance=Provenance(
                    # The goal is free-form text a human typed, so it is every bit
                    # as likely to contain a member id or a name as a form field
                    # is — "look up member 12345's balance". Provenance is
                    # committed with the artifact, so it gets redacted like
                    # anything else. Caught by a test that simply asserted the
                    # member id appears nowhere in the artifact.
                    goal=redact.text(run.goal) or run.goal,
                    model=run.model, run_id=run.run_id,
                    steps_explored=run.turns_used),
            )
        except ValueError as exc:
            # The schema's own validators are the last line: a discovered artifact
            # that does not satisfy them never becomes a file. This is where
            # "required output never extracted" gets caught, for instance.
            return None, f"the discovered flow does not form a valid capability: {exc}"
        return cap, None

    @staticmethod
    def _success_condition(success_text: str | None, steps: list[Step],
                           scope: str) -> Condition | None:
        if success_text:
            return Condition(kind=ConditionKind.TEXT_PRESENT,
                             text=success_text.strip(), scope=scope)
        # Fall back to the last verified checkpoint. It is weaker than a stated
        # success condition — it says "we got to the last page" rather than "the
        # goal was achieved" — so it is the fallback and not the default.
        for step in reversed(steps):
            if step.checkpoint is not None:
                return step.checkpoint
        return None

    # -- helpers ------------------------------------------------------------

    def _stuck(self, run: DiscoveryRun, obs: Observation, kind: InterventionKind,
               summary: str, detail: str, redact: Redactor) -> InterventionRequest:
        return InterventionRequest(
            kind=kind, run_id=run.run_id, summary=summary, detail=detail,
            asked_of_human="look at where the run stopped and either complete the "
                           "step by hand or refine the goal",
            location=obs.location,
            visible_text=[redact.text(m) or "" for m in obs.markers[:6]],
            context={"turns_used": run.turns_used})


def _step_id(decision: Decision, n: int) -> str:
    return f"{decision.verb.value}_{n}"


def _gate_step(n: int, decision: Decision, risk: RiskClass) -> Step:
    """A minimal Step purely so the existing risk gate can judge it.

    Discovery has no recorded step yet — that is what it is trying to produce —
    so it synthesises one. Reusing the gate rather than writing a second policy
    check is the whole reason the gate takes a Step and not a capability.
    """
    return Step(id=f"step_{n}", description=decision.reasoning or decision.describe(),
                action=ActionKind.CLICK, risk=risk,
                target=_ANY_TARGET)


def _placeholder_step() -> Step:
    return Step(id="placeholder", description="placeholder",
                action=ActionKind.NAVIGATE, value="/")


def _probe_capability(spec: CapabilitySpec) -> Capability:
    """A stand-in capability so admission can be checked BEFORE exploring.

    The allowlist has to apply to discovery too — arguably more than to replay,
    since discovery is the run that goes somewhere nobody has reviewed yet.
    """
    return Capability(
        id=spec.id, name=spec.name, description=spec.description,
        app=spec.app, inputs=spec.inputs, outputs=[],
        steps=[_placeholder_step()],
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="placeholder"))


def _in_flight_capability(spec: CapabilitySpec) -> Capability:
    """A synthetic capability so the risk gate can judge a step mid-discovery.

    Discovery has no capability yet — producing one is the whole point — but the
    gate takes a Step, and reusing it is far better than a second policy check
    that will drift from the first.
    """
    return Capability(
        id=spec.id, name=spec.name,
        description="synthesised so the risk gate can judge an in-flight step",
        app=spec.app,
        steps=[_placeholder_step()],
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="placeholder"))


def _entry(redact: Redactor, *, n: int, observation: str, decision: str,
           reasoning: str, outcome: str, note: str | None = None,
           observed: tuple[str, ...] = ()) -> TranscriptEntry:
    """The single place a transcript entry is built, so redaction cannot be
    forgotten at one of the six call sites that create one.

    Free text gets the stricter redactor — the one that also masks values read
    off the screen — because a model summarising its own work will quote them.
    The structured `decision` line does not: masking "value:Savings" there would
    destroy the only record of what the model actually chose.
    """
    free = redact.with_observed(observed) if observed else redact
    return TranscriptEntry(
        n=n,
        observation=redact.text(observation) or "",
        decision=redact.text(decision) or "",
        reasoning=free.text(reasoning) or "",
        outcome=free.text(outcome) or "",
        note=free.text(note),
    )


def _observed_values(obs: Observation) -> tuple[str, ...]:
    """Application data visible on this screen, for the free-text redactor.

    Values, plus any LABEL containing a digit. The second half is not tidiness:
    an account number sits on the label side of a grid row ("SAV-0001122" labels
    "Savings"), so a values-only rule leaked it while masking the member's name —
    caught by grepping the committed evidence after a real run.

    A digit is the separator between furniture and data. "Member Name", "Branch"
    and "Status" are the page's structure and appear on every record; anything
    with a number in it is about THIS one.
    """
    out = {v for _, v in obs.readables}
    out |= {k for k, _ in obs.readables if any(c.isdigit() for c in k)}
    return tuple(out)


def _finish(run: DiscoveryRun, started: float) -> DiscoveryRun:
    run.duration_ms = (time.perf_counter() - started) * 1000
    return run


_ANY_TARGET = Target(primary=Locator(strategy=Strategy.ROLE_NAME, role="button",
                                     name="placeholder"))
