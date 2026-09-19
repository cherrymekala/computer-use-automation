"""The deterministic replay engine.

**There is no model in this file, and there is no model reachable from it.** That
is the central claim of the whole system, so it is enforced by a test that walks
the import graph rather than by this sentence (`tests/test_replay_has_no_model.py`).

What replaces the model is the artifact. Every decision the engine makes at
runtime — which control to act on, what a screen means, whether to retry, whether
to stop — is read out of the `Capability`, which is data a human approved. The
engine contributes exactly one thing: the ORDER those questions are asked in.

That order is the design, so it is worth stating plainly. For each step:

    1. substitute parameters        (validated before the browser ever opened)
    2. act
    3. re-observe once, and cache   (everything below judges the SAME moment)
    4. match OUTCOME RULES          <- before the checkpoint, deliberately
    5. if RECOVERABLE, recover and go back to 2, bounded
    6. if the action failed and nothing explained it, stop: unclassified failure
    7. assert the CHECKPOINT
    8. extract declared outputs

Step 4 before step 7 is the single most important line here. Reverse them and
looking up a member who does not exist is reported as "expected 'Member Detail',
did not find it" — a checkpoint failure, indistinguishable from the app being
broken. The caller asked a question; "no such member" is the ANSWER to it. This
ordering is what makes the taxonomy below real rather than aspirational.
"""
from __future__ import annotations

import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any

from ..artifact.models import (
    PARAM_REF,
    Capability,
    OutcomeClass,
    OutcomeRule,
    Recovery,
    RecoveryAction,
    RiskClass,
    Step,
)
from ..escalation.handoff import Handoff, NoOperator, Operator
from ..intervention import InterventionKind, InterventionRequest
from ..safety.approval import ApprovalRequest
from ..safety.policy import Decision, Guard, Policy
from ..safety.redaction import Redactor
from ..surface.base import Surface, SupportsEvidence
from ..surface.types import Action, ActionKind, ActionResult
from .conditions import Sensor
from .result import GateRecord, HandoffRecord, ReplayResult, ReplayStatus, StepRecord

#: A hard ceiling on recoveries within one step, on top of each rule's own
#: `max_attempts`. Two rules that each permit 5 attempts and keep re-triggering
#: each other is a livelock; this is the backstop that turns it into a bounded
#: failure. Unbounded retry is the classic way an automation hangs forever
#: instead of failing, and a hang is much worse than a failure — nobody gets paged
#: for a job that is still "running".
MAX_RECOVERIES_PER_STEP = 6

#: How many times one step may be handed to a person. One, deliberately: if a
#: human hands the session back and the step immediately needs a human again,
#: that is not progress, it is a loop with a person inside it.
MAX_ESCALATIONS_PER_STEP = 1

#: How many times a run may rewind to its declared resume point. One: a second
#: rewind means the handoff did not actually fix anything, and looping a person
#: through the same failure is worse than reporting it.
MAX_REWINDS = 1


class _Resumed(str, Enum):
    """What happened after a control transfer. Internal to the step loop."""
    RETRY = "retry"             # they fixed it; run the step again
    ALREADY_DONE = "already"    # they did the step themselves; do NOT repeat it
    BLOCKED = "blocked"         # they left us somewhere we are not allowed to be


_RESUMED = _Resumed.RETRY
_RESUMED_AND_SATISFIED = _Resumed.ALREADY_DONE


@dataclass(frozen=True)
class ReplayConfig:
    settle_ms: int = 350
    """Pause after each action before observing.

    Present because this drives a real UI, not because it is principled. The
    honest version of "wait for the app to settle" is a checkpoint, and that is
    what steps declare — this only stops us observing the outgoing page.
    """

    evidence_dir: Path | None = None


@dataclass
class _StepOutcome:
    """Internal: what the step loop decided. Not part of the contract."""
    record: StepRecord
    rule: OutcomeRule | None = None
    stop: ReplayStatus | None = None
    extracted: tuple[str, Any] | None = None
    evidence_worthy: bool = False
    gates: list[GateRecord] = dataclass_field(default_factory=list)
    handoffs: list[HandoffRecord] = dataclass_field(default_factory=list)
    rewind: bool = False


# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------

def validate_inputs(cap: Capability, values: dict[str, Any]) -> list[str]:
    """Check the call against the declared contract. Returns a list of problems.

    Separate from the engine and importable on its own so a caller can check a
    call before paying for a browser at all. Rejecting `member_id="abc"` costs
    microseconds here; discovering it as a validation banner four steps into a UI
    flow costs a session, a screenshot and somebody's afternoon.
    """
    problems: list[str] = []
    declared = {p.name: p for p in cap.inputs}

    for extra in sorted(set(values) - set(declared)):
        # Not ignored: a typo'd parameter name that is silently dropped means the
        # capability runs with a default and returns a confident wrong answer.
        problems.append(f"unknown input {extra!r}; expected one of {sorted(declared)}")

    for name, param in declared.items():
        if name not in values or values[name] is None:
            if param.required:
                problems.append(f"missing required input {name!r}")
            continue
        raw = values[name]
        if param.type == "boolean" and not isinstance(raw, bool):
            problems.append(f"input {name!r} must be a boolean")
            continue
        if param.type in ("integer", "number", "money") and isinstance(raw, bool):
            problems.append(f"input {name!r} must be numeric, got a boolean")
            continue
        if param.type == "integer" and not isinstance(raw, int):
            problems.append(f"input {name!r} must be an integer")
            continue
        if param.pattern and not re.fullmatch(param.pattern, str(raw)):
            # The pattern is quoted but the VALUE is not — it may be PII, and an
            # error message is a log line like any other.
            problems.append(f"input {name!r} does not match required pattern "
                            f"{param.pattern!r}")
    return problems


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _gate(decision: Decision, step_id: str | None = None) -> GateRecord:
    return GateRecord(
        step_id=step_id,
        rule=decision.rule,
        verdict=decision.verdict.value,
        reason=decision.reason,
        approver=decision.approval.approver if decision.approval else None,
        approved=decision.approval.granted if decision.approval else None,
    )


def _portable(path: str) -> str:
    """Record evidence paths relative to where the run happened.

    These files are committed. An absolute path bakes somebody's home directory
    into a deliverable and is meaningless on the reviewer's machine.
    """
    try:
        return str(Path(path).resolve().relative_to(Path.cwd()))
    except ValueError:
        return path


_NUMERIC = re.compile(r"-?\d+(?:\.\d+)?")


def _transform(raw: str | None, kind: str) -> Any:
    """Turn what was read off the screen into the declared output type.

    `money` becomes a `Decimal`, never a float. This is a banking flow; binary
    floating point cannot represent 4812.55 exactly, and a balance that is right
    to fourteen decimal places is still wrong.
    """
    text = (raw or "").strip()
    if kind == "text":
        return raw or ""
    if kind == "trim":
        return text
    cleaned = text.replace(",", "").replace("$", "").replace("£", "").replace("€", "")
    match = _NUMERIC.search(cleaned)
    if not match:
        raise ValueError(f"cannot read a {kind} from {text!r}")
    if kind == "number":
        return float(match.group())
    try:
        return Decimal(match.group())
    except InvalidOperation as exc:
        raise ValueError(f"cannot read money from {text!r}") from exc


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class ReplayEngine:
    """Executes a `Capability` against a `Surface`. Nothing else.

    It holds no knowledge of any application. "No member found" means
    MEMBER_NOT_FOUND because an artifact says so; teaching the system a new
    business outcome is a reviewable data change, not a code change. That
    separation is what lets this be approved once and trusted afterwards.
    """

    def __init__(self, surface: Surface, config: ReplayConfig | None = None,
                 guard: Guard | None = None, operator: Operator | None = None) -> None:
        self._surface = surface
        self.config = config or ReplayConfig()
        # No operator means escalation is reported and the run ends as
        # NEEDS_HUMAN — what an unattended job should do. Deliberately the
        # default, so "nobody configured an operator" can never silently become
        # "the automation waited five minutes for a person who was not coming".
        self.operator = operator or NoOperator()
        # No guard means no reach. `Policy(allowed_origins=[])` denies everything,
        # so forgetting to configure a policy produces an immediate, explicit
        # BLOCKED rather than an ungoverned run. A guardrail that fails open is a
        # comment; this one fails closed and says so.
        self.guard = guard or Guard(Policy(allowed_origins=[]))

    # -- public -------------------------------------------------------------

    def run(self, cap: Capability, inputs: dict[str, Any] | None = None) -> ReplayResult:
        values = dict(inputs or {})
        started = time.perf_counter()
        result = ReplayResult(
            run_id=f"replay-{uuid.uuid4().hex[:10]}",
            capability_id=cap.id,
            capability_version=cap.version,
            status=ReplayStatus.SUCCESS,
            started_at=datetime.now(timezone.utc),
            used_model=False,   # structurally true; see the module docstring
        )

        # Two different kinds of "no", kept apart because the remedies differ.
        # A malformed call is the caller's to fix; a policy refusal needs a human
        # to grant something. Telling an operator to check their inputs when the
        # real problem was an unapproved artifact wastes the first hour.
        contract_problem = self._preflight(cap, values)
        if contract_problem:
            return self._finish(result, ReplayStatus.REJECTED, started, error=contract_problem)

        admission = self.guard.admit(cap)
        result.gates.append(_gate(admission))
        if not admission.allowed:
            return self._finish(result, ReplayStatus.BLOCKED, started,
                                error=f"blocked by {admission.rule}: {admission.reason}")

        sensor = Sensor(self._surface, values)
        redact = Redactor.for_run(cap, values)

        index = 0
        rewinds = 0
        while index < len(cap.steps):
            step = cap.steps[index]
            outcome = self._run_step(cap, step, values, sensor, redact, result.run_id)
            result.steps.append(outcome.record)
            result.gates.extend(outcome.gates)
            result.handoffs.extend(outcome.handoffs)

            if outcome.extracted:
                name, value = outcome.extracted
                result.outputs[name] = value

            if outcome.stop is not None:
                if outcome.rule is not None:
                    result.outcome_code = outcome.rule.code
                    result.outcome_message = outcome.rule.message
                if outcome.evidence_worthy:
                    result.evidence = self._capture_evidence(
                        result.run_id, step.id, self._scope_of(step))
                return self._finish(
                    result, outcome.stop, started,
                    error=outcome.record.error, failed_step=step.id)

            if outcome.rewind:
                if rewinds >= MAX_REWINDS:
                    # Asked a person twice and it is still not fixed. Falling
                    # through here instead would run the remaining steps against
                    # a broken session and report a success-condition failure,
                    # which tells an operator nothing about what actually
                    # happened.
                    return self._finish(
                        result, ReplayStatus.NEEDS_HUMAN, started,
                        error=(f"handed over {rewinds + 1} time(s) and step "
                               f"{step.id} still cannot proceed"),
                        failed_step=step.id)
                # A person took over and their fix reset the application further
                # back than this step. How far back cannot be inferred, so the
                # artifact says — see Capability.resume_from.
                rewinds += 1
                index = next(i for i, s in enumerate(cap.steps)
                             if s.id == cap.resume_from)
                result.outputs.clear()
                sensor.invalidate()
                continue
            index += 1

        # Every step ran. Two things still have to be true.
        sensor.invalidate()
        if not sensor.holds(cap.success):
            # The per-step checkpoints all passed and we still are not where we
            # should be. That is exactly what this condition exists to catch:
            # arriving somewhere plausible but wrong.
            result.evidence = self._capture_evidence(
                result.run_id, "success", cap.success.scope)
            return self._finish(result, ReplayStatus.FAILED, started,
                                error="success condition failed: " + sensor.explain(cap.success))

        missing = [o.name for o in cap.outputs if o.required and o.name not in result.outputs]
        if missing:
            return self._finish(result, ReplayStatus.FAILED, started,
                                error=f"required output(s) {missing} were never produced")

        return self._finish(result, ReplayStatus.SUCCESS, started)

    # -- pre-flight ---------------------------------------------------------

    def _preflight(self, cap: Capability, values: dict[str, Any]) -> str | None:
        if cap.app.surface != getattr(self._surface, "surface_id", None):
            return (f"capability targets surface {cap.app.surface!r} but this is "
                    f"{getattr(self._surface, 'surface_id', '?')!r}")
        problems = validate_inputs(cap, values)
        if problems:
            return "input validation failed: " + "; ".join(problems)
        return None

    # -- one step -----------------------------------------------------------

    def _run_step(self, cap: Capability, step: Step, values: dict[str, Any],
                  sensor: Sensor, redact: Redactor, run_id: str) -> _StepOutcome:
        sent = self._substitute(step.value, values)
        record = StepRecord(
            step_id=step.id,
            description=step.description,
            action=step.action,
            ok=False,
            value_sent=redact.text(sent),
            recorded_index=step.target.recorded_index if step.target else None,
        )
        out = _StepOutcome(record=record)

        # The risk gate runs BEFORE the action, not around the run. A capability
        # can be nine harmless reads and one irreversible write; a wrapper around
        # the whole thing could only approve or refuse all ten, so it would get
        # configured to "approve" and stop being a control.
        gate = self.guard.check_step(cap, step, ApprovalRequest(
            run_id=run_id,
            capability_id=cap.id,
            capability_version=cap.version,
            step_id=step.id,
            step_description=step.description,
            inputs=redact.summarise_inputs(values),
        ))
        if step.risk is RiskClass.IRREVERSIBLE or not gate.allowed:
            # Every irreversible step is recorded whichever way it went — an audit
            # trail showing only denials cannot prove anything. Read-only allows
            # are not: a line per step saying "this was a read" buries the
            # entries that matter.
            out.gates.append(_gate(gate, step.id))
        if not gate.allowed:
            record.attempted = False
            record.error = f"blocked by {gate.rule}: {gate.reason}"
            out.stop = ReplayStatus.BLOCKED
            # Deliberately NOT evidence_worthy. A policy refusal is a recorded
            # decision, not a mystery — the gate record already says exactly what
            # denied it and why. Capturing a screenshot here would write a PNG of
            # a filled-in form containing a member's details, to diagnose nothing.
            return out

        per_code: Counter[str] = Counter()
        action_result: ActionResult | None = None

        while True:
            # Only act when there is something to act on: the first pass, or a
            # retry after an action that never landed. A recovery that fires AFTER
            # a successful action must not repeat it — dismissing a modal that
            # popped up over a confirmation page would otherwise open a second
            # account. "Recovery never re-runs a committed action" is a safety
            # property, not an optimisation.
            if action_result is None or not action_result.ok:
                action_result = self._act(step, sent)
                self._absorb(record, action_result, redact)
                sensor.invalidate()
                if self.config.settle_ms:
                    time.sleep(self.config.settle_ms / 1000)

            # BEFORE anything reads meaning out of this page. The artifact said
            # where it meant to go; this is the only check that notices the app
            # took us somewhere else — an SSO host, a misconfigured tenant,
            # another application entirely. Running it after classification would
            # mean matching outcome rules against, and extracting outputs from, a
            # page we are not allowed to be on.
            where = self.guard.check_location(
                cap, sensor.observe(self._scope_of(step)).location)
            if not where.allowed:
                out.gates.append(_gate(where, step.id))
                record.error = f"blocked by {where.rule}: {where.reason}"
                out.stop, out.evidence_worthy = ReplayStatus.BLOCKED, True
                return out

            rule = self._match_outcome(cap, step, sensor)

            if rule is not None and rule.classify is OutcomeClass.RECOVERABLE:
                assert rule.recovery is not None   # guaranteed by OutcomeRule's validator
                per_code[rule.code] += 1
                if (per_code[rule.code] > rule.recovery.max_attempts
                        or record.recovery_attempts >= MAX_RECOVERIES_PER_STEP):
                    # A recovery that never clears is not recoverable any more.
                    # Routed to NEEDS_HUMAN rather than FAILED because the session
                    # is still alive and a person genuinely can dismiss whatever
                    # the declared recovery could not — we have an escalation path,
                    # so using it loses nothing and ends more runs usefully.
                    record.outcome_code, record.outcome_class = rule.code, rule.classify
                    record.error = (f"recovery for {rule.code} did not clear after "
                                    f"{per_code[rule.code] - 1} attempt(s)")
                    out.rule, out.stop, out.evidence_worthy = rule, ReplayStatus.NEEDS_HUMAN, True
                    return out
                self._recover(cap, rule.recovery, sensor)
                record.recovery_attempts += 1
                continue

            if rule is not None:
                record.outcome_code, record.outcome_class = rule.code, rule.classify
                if rule.classify is OutcomeClass.BUSINESS_OUTCOME:
                    # The run worked. This IS the answer, so it is not an error and
                    # `record.ok` stays as whatever the action actually did.
                    record.error = None
                    out.rule, out.stop = rule, ReplayStatus.BUSINESS_OUTCOME
                    return out
                record.error = rule.message or rule.code

                if (rule.classify is OutcomeClass.NEEDS_HUMAN
                        and record.escalations < MAX_ESCALATIONS_PER_STEP):
                    # This is what NEEDS_HUMAN exists for: not a nicer error
                    # message, but an actual offer to hand the live session to a
                    # person. If nobody takes it, the run ends exactly as it would
                    # have without an operator configured.
                    handled = self._escalate(cap, step, rule, sensor, redact, out, run_id)
                    if handled is _Resumed.BLOCKED:
                        record.escalations += 1
                        record.error = "blocked after handoff: " + (
                            "the operator left the session outside the allowlist")
                        return out
                    if handled is not None:
                        record.escalations += 1
                        if handled is _RESUMED_AND_SATISFIED:
                            # the person already did it. Re-running the
                            # action would do it twice — on the open-an-account
                            # step, that is a second account.
                            record.ok, record.checkpoint_ok = True, True
                            record.outcome_code = record.outcome_class = None
                            record.error = None
                            return out
                        record.outcome_code = record.outcome_class = None
                        record.error = None
                        if cap.resume_from and cap.resume_from != step.id:
                            # Restart the flow at the declared point rather than
                            # here: the person's fix may have discarded what
                            # earlier steps set up.
                            out.rewind = True
                            return out
                        action_result = None      # re-run this step from the top
                        continue

                out.rule = rule
                out.stop = (ReplayStatus.NEEDS_HUMAN
                            if rule.classify is OutcomeClass.NEEDS_HUMAN
                            else ReplayStatus.FAILED)
                out.evidence_worthy = True
                return out

            if not action_result.ok:
                # Nothing in the artifact explains this. Unclassified failure is a
                # real category and pretending otherwise — mapping it onto the
                # nearest declared outcome — would be lying to the caller.
                out.stop, out.evidence_worthy = ReplayStatus.FAILED, True
                return out

            if step.checkpoint is not None:
                record.checkpoint_ok = sensor.holds(step.checkpoint)
                if not record.checkpoint_ok:
                    record.error = "checkpoint failed: " + sensor.explain(step.checkpoint)
                    out.stop, out.evidence_worthy = ReplayStatus.FAILED, True
                    return out

            if step.extract is not None:
                try:
                    out.extracted = (step.extract.output,
                                     _transform(action_result.read_value, step.extract.transform))
                    record.extracted = redact.output(*out.extracted)
                except ValueError as exc:
                    record.error = f"extraction failed: {exc}"
                    out.stop, out.evidence_worthy = ReplayStatus.FAILED, True
                    return out

            return out

    # -- mechanics ----------------------------------------------------------

    @staticmethod
    def _substitute(raw: str | None, values: dict[str, Any]) -> str | None:
        if not raw:
            return raw
        return PARAM_REF.sub(lambda m: str(values.get(m.group(1), "")), raw)

    def _act(self, step: Step, value: str | None) -> ActionResult:
        return self._surface.act(Action(
            kind=step.action, target=step.target, value=value, timeout_ms=step.timeout_ms))

    @staticmethod
    def _absorb(record: StepRecord, res: ActionResult, redact: Redactor) -> None:
        record.ok = res.ok
        record.resolved_via = res.resolved_via
        record.resolved_index = res.resolved_index
        record.duration_ms += res.duration_ms
        # Surface errors quote what was typed — `could not fill '881234' into ...`
        # — so this is one of the likeliest places for PII to reach a committed file.
        record.error = redact.text(res.error)

    @staticmethod
    def _match_outcome(cap: Capability, step: Step, sensor: Sensor) -> OutcomeRule | None:
        """First rule that holds wins, so declaration order is significant.

        Deliberately first-match rather than most-specific-match: "most specific"
        would need a relevance metric over conditions, which is a scoring function
        nobody can predict from reading the artifact. A reviewer can read a list
        top to bottom and know what will happen.

        The step's own rules are tried before the capability's, so a step can give
        a local meaning to something otherwise handled generically.
        """
        return next((r for r in (*step.outcomes, *cap.outcomes) if sensor.holds(r.when)), None)

    def _recover(self, cap: Capability, recovery: Recovery, sensor: Sensor) -> None:
        if recovery.action is RecoveryAction.DISMISS and recovery.target is not None:
            self._surface.act(Action(kind=ActionKind.CLICK, target=recovery.target))
        elif recovery.action is RecoveryAction.RELOAD:
            self._surface.act(Action(kind=ActionKind.NAVIGATE, value=cap.app.entry_point))
        if recovery.wait_ms:
            time.sleep(recovery.wait_ms / 1000)
        sensor.invalidate()

    # -- escalation ---------------------------------------------------------

    def _escalate(self, cap: Capability, step: Step, rule: OutcomeRule,
                  sensor: Sensor, redact: Redactor, out: _StepOutcome,
                  run_id: str) -> object | None:
        """Offer the live session to a person. Returns None if nobody took it.

        Everything after a resume treats the session as an UNTRUSTED state
        transition. A person handing a browser back is not the same as
        an automation resuming its own work: they may have signed in, or navigated
        somewhere else entirely, or opened a different record, or finished the job
        themselves and then some.
        """
        scope = self._scope_of(step)
        obs = sensor.observe(scope)
        before = self._fingerprint()

        handoff = Handoff(
            request=InterventionRequest(
                kind=InterventionKind.SESSION,
                run_id=run_id,
                summary=f"{cap.id} needs a person at step {step.id}",
                detail=rule.message or rule.code,
                asked_of_human=(
                    "resolve this in the browser — the session is live and yours "
                    "— then hand control back; the automation continues from here"),
                capability_id=cap.id, step_id=step.id, location=obs.location,
                visible_text=[redact.text(m) or "" for m in obs.markers[:6]],
            ),
            attach_url=getattr(self._surface, "cdp_endpoint", None),
            fingerprint=before,
        )

        resume = self.operator.take_over(handoff)
        after = self._fingerprint()
        out.handoffs.append(HandoffRecord(
            step_id=step.id, reason=rule.code, operator=resume.by or self.operator.name,
            resumed=resume.resumed, note=resume.note, before=before, after=after))
        if not resume.resumed:
            return None

        sensor.invalidate()

        # 1. Where did they leave us? Before anything reads meaning out of it.
        where = self.guard.check_location(cap, sensor.observe(scope).location)
        if not where.allowed:
            out.gates.append(_gate(where, step.id))
            out.stop = ReplayStatus.BLOCKED
            return _Resumed.BLOCKED

        # 2. Did they already do it? Reusing the checkpoint the artifact already
        #    declares, rather than inventing a second notion of "done".
        if (step.checkpoint is not None and step.action is not ActionKind.READ
                and sensor.holds(step.checkpoint)):
            return _RESUMED_AND_SATISFIED

        return _RESUMED

    def _fingerprint(self) -> dict[str, str]:
        probe = getattr(self._surface, "session_fingerprint", None)
        return probe() if callable(probe) else {}

    def _capture_evidence(self, run_id: str, label: str, scope: str) -> list[str]:
        """Requirement 3.5's 'at least one richer signal on failure'.

        Optional by design: a surface that cannot produce a screenshot should not
        have to pretend it can, so this is a capability check rather than a method
        on the Surface protocol.

        The raw dump is taken in the SCOPE the failing step was working in. Taken
        at the default scope instead, our first evidence run produced a six-line
        file describing two iframes — technically a snapshot, and worth nothing to
        whoever has to read it.
        """
        if self.config.evidence_dir is None or not isinstance(self._surface, SupportsEvidence):
            return []
        out: list[str] = []
        base = self.config.evidence_dir / f"{run_id}-{label}"
        shot = self._surface.screenshot(str(base.with_suffix(".png")))
        if shot:
            out.append(_portable(shot))
        raw = self._surface.snapshot_raw(scope)
        if raw:
            path = base.with_suffix(".a11y.txt")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(raw, encoding="utf-8")
            out.append(_portable(str(path)))
        return out

    @staticmethod
    def _scope_of(step: Step) -> str:
        if step.target is not None:
            return step.target.scope
        return step.checkpoint.scope if step.checkpoint else "main"

    @staticmethod
    def _finish(result: ReplayResult, status: ReplayStatus, started: float, *,
                error: str | None = None, failed_step: str | None = None) -> ReplayResult:
        result.status = status
        result.duration_ms = (time.perf_counter() - started) * 1000
        if status.is_terminal_error or status is ReplayStatus.NEEDS_HUMAN:
            result.error = error
            result.failed_step = failed_step
        return result
