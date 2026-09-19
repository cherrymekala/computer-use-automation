"""The result contract — what a caller gets back from a replay.

This is the other half of the artifact's contract. `Capability.tool_schema()` says
what goes in; this says what comes out. Both are typed, both are part of the
reviewable surface, and neither is a dict of strings.

The shape is driven by one question: **what does the caller have to branch on?**

    status == SUCCESS           -> use `outputs`
    status == BUSINESS_OUTCOME  -> use `outcome_code`; this IS the answer
    status == NEEDS_HUMAN       -> escalate; the session is still alive
    status == FAILED            -> log `error` and `evidence`; do not retry blindly
    status == REJECTED          -> fix the call; nothing was touched
    status == BLOCKED           -> policy said no; get an approval, don't retry

Note what is NOT here: no exception. The brief's "most common design mistake" is
collapsing a business answer into a failure, and the second most common is
signalling every outcome by raising. A caller that has to read exception types to
tell "no such member" from "the app is down" will get it wrong.
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from ..artifact.models import OutcomeClass
from ..surface.types import ActionKind, Strategy


class ReplayStatus(str, Enum):
    SUCCESS = "success"
    """Every step ran, the success condition held, all required outputs extracted."""

    BUSINESS_OUTCOME = "business_outcome"
    """A declared, recognised answer. The run WORKED; the answer happens to be
    'no such member'. Separate from SUCCESS because `outputs` will be incomplete,
    and separate from FAILED because nothing went wrong. Never retry."""

    NEEDS_HUMAN = "needs_human"
    """Stopped at a point a person could resolve in the live session. The session
    is deliberately left open — see cua/escalation."""

    FAILED = "failed"
    """Stopped and no one can continue from here in-session. Carries evidence."""

    REJECTED = "rejected"
    """The CALL was wrong: bad inputs, wrong surface. Nothing was touched. The
    cheapest place to fail, and always the caller's to fix."""

    BLOCKED = "blocked"
    """POLICY said no — an unapproved artifact, an origin outside the allowlist,
    an irreversible step nobody approved.

    Separate from REJECTED because the remedy is completely different: a rejected
    call is fixed by the caller changing their arguments, a blocked one by a human
    granting something. Collapsing them would send an operator to debug an input
    that was never the problem. Separate from FAILED because nothing broke — the
    system did exactly what it was told to do."""

    @property
    def is_terminal_error(self) -> bool:
        return self in (ReplayStatus.FAILED, ReplayStatus.REJECTED, ReplayStatus.BLOCKED)


class StepRecord(BaseModel):
    """One step's worth of what happened. The trace is part of the contract, not
    a debug log — a reviewer reads this to decide whether a capability is behaving,
    and the drift fields below are read by whatever watches for app upgrades."""

    step_id: str
    description: str
    action: ActionKind
    ok: bool
    attempted: bool = Field(
        default=True,
        description="False when the step was stopped by a gate before the action "
                    "was performed. Distinguished from ok=False because 'the "
                    "click failed' and 'the click never happened' are very "
                    "different things to read in an audit trail — the second is "
                    "the one that proves no account was opened.")
    duration_ms: float = 0.0

    value_sent: str | None = Field(
        default=None,
        description="What was typed, with sensitive inputs replaced by their "
                    "parameter name. Never the raw value — see Capability."
                    "sensitive_inputs.")

    resolved_via: Strategy | None = None
    resolved_index: int | None = Field(
        default=None, description="Position in the locator chain that matched.")
    recorded_index: int | None = Field(
        default=None, description="Position that matched when this was discovered.")

    checkpoint_ok: bool | None = Field(
        default=None, description="None when the step declares no checkpoint.")
    outcome_code: str | None = None
    outcome_class: OutcomeClass | None = None
    recovery_attempts: int = 0
    escalations: int = 0
    extracted: Any | None = None
    error: str | None = None

    @property
    def drifted(self) -> bool:
        """The locator chain resolved somewhere other than where it was recorded.

        Not a failure — the step worked. It is an early warning that the app
        changed underneath the artifact, which is the signal you want BEFORE the
        day the chain runs out of fallbacks entirely. Unknowable, and therefore
        false, when the artifact predates this field.
        """
        return (self.recorded_index is not None
                and self.resolved_index is not None
                and self.resolved_index != self.recorded_index)

    def line(self) -> str:
        flag = "ok  " if self.ok else ("FAIL" if self.attempted else "GATE")
        via = f"chain[{self.resolved_index}] {self.resolved_via.value}" \
            if self.resolved_index is not None and self.resolved_via else "-"
        bits = [f"  {flag}  {self.step_id:<22} {self.action.value:<9} {via:<28}"
                f"{self.duration_ms:6.0f}ms"]
        if self.drifted:
            bits.append(f"  DRIFT recorded={self.recorded_index}")
        if self.recovery_attempts:
            bits.append(f"  recovered x{self.recovery_attempts}")
        if self.escalations:
            bits.append(f"  handed over x{self.escalations}")
        if self.outcome_code:
            bits.append(f"  -> {self.outcome_code}")
        if self.extracted is not None:
            bits.append(f"  extracted={self.extracted!r}")
        return "".join(bits)


class GateRecord(BaseModel):
    """One safety decision, kept in the result.

    The audit trail is part of the contract rather than a side-channel log,
    because the question an auditor asks is "who approved this run, and what
    exactly did they approve" — and the answer has to live with the run, not in a
    file on a machine that has since been recycled.

    Allowed decisions are recorded too. "Permitted" and "unobserved" are not the
    same thing, and a trail that only shows denials cannot prove anything.
    """
    step_id: str | None = None
    rule: str
    verdict: str
    reason: str
    approver: str | None = None
    approved: bool | None = None

    def line(self) -> str:
        where = f"@{self.step_id}" if self.step_id else ""
        who = f" by {self.approver}" if self.approver else ""
        return f"  gate {self.verdict:<5} {self.rule}{where}{who}: {self.reason}"


class HandoffRecord(BaseModel):
    """One control transfer, with the evidence that it was the same session.

    `before` and `after` are the browser's own account of which tab was being
    driven and what cookies it held. They are recorded rather than asserted
    because "a person operated the same session" is a claim that should be
    falsifiable: a relaunched browser has a different target id and an empty
    cookie jar, and both would show up right here.
    """
    step_id: str
    reason: str
    operator: str
    resumed: bool
    note: str = ""
    before: dict[str, str] = Field(default_factory=dict)
    after: dict[str, str] = Field(default_factory=dict)

    @property
    def same_tab(self) -> bool | None:
        a, b = self.before.get("target_id"), self.after.get("target_id")
        if not a or not b or "unavailable" in (a, b):
            return None
        return a == b

    def line(self) -> str:
        verdict = {True: "same tab", False: "DIFFERENT TAB", None: "tab unknown"}[
            self.same_tab]
        return (f"  handoff {'resumed' if self.resumed else 'declined':<8} "
                f"{self.step_id} via {self.operator} [{verdict}]: {self.note}")


class ReplayResult(BaseModel):
    run_id: str
    capability_id: str
    capability_version: str
    status: ReplayStatus

    outputs: dict[str, Any] = Field(default_factory=dict)
    outcome_code: str | None = None
    outcome_message: str | None = None
    error: str | None = Field(
        default=None,
        description="Populated for FAILED and REJECTED. Written to be actionable "
                    "on its own, without a screenshot.")

    steps: list[StepRecord] = Field(default_factory=list)
    handoffs: list[HandoffRecord] = Field(
        default_factory=list,
        description="Control transfers to a human during this run.")
    gates: list[GateRecord] = Field(
        default_factory=list,
        description="Every safety decision taken during this run, allowed ones "
                    "included. This is the audit trail.")
    failed_step: str | None = None
    evidence: list[str] = Field(
        default_factory=list,
        description="Paths to artifacts captured at the point of failure. "
                    "Requirement 3.5's 'at least one richer signal'.")

    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    duration_ms: float = 0.0
    used_model: bool = Field(
        default=False,
        description="Always False, and asserted in tests. It is here so the claim "
                    "'no model in the replay loop' is machine-checkable in the "
                    "evidence rather than a sentence in a README.")

    @property
    def drifted_steps(self) -> list[StepRecord]:
        return [s for s in self.steps if s.drifted]

    def summary(self) -> str:
        head = f"{self.capability_id} v{self.capability_version} -> {self.status.value.upper()}"
        lines = [head, f"  run {self.run_id}   {self.duration_ms:.0f}ms   model_used={self.used_model}"]
        lines += [s.line() for s in self.steps]
        lines += [g.line() for g in self.gates]
        lines += [h.line() for h in self.handoffs]
        if self.outcome_code:
            lines.append(f"  outcome  {self.outcome_code}: {self.outcome_message or ''}")
        if self.outputs:
            lines.append(f"  outputs  {self.outputs}")
        if self.error:
            lines.append(f"  error    {self.error}")
        if self.evidence:
            lines.append(f"  evidence {', '.join(self.evidence)}")
        if self.drifted_steps:
            lines.append(f"  DRIFT    {len(self.drifted_steps)} step(s) resolved "
                         f"differently than when recorded")
        return "\n".join(lines)
