"""One shape for "a human is needed here".

Three separate places in this system reach the same conclusion by different
routes, and the question is whether they should share a type. They should:

    discovery   the loop is stuck — repeating itself, or out of budget
    replay      a NEEDS_HUMAN outcome, or a recovery that never cleared
    safety      an irreversible step nobody has approved

An operator does not care which of those happened. They care about the same four
things every time: what was being attempted, where it stopped, what the screen
says now, and what they are being asked to do. A system with three near-identical
request types ends up with three consoles, three notification paths and two of
them subtly out of date.

Deliberately NOT carrying a live session handle. That is step 7's job, and
conflating "I need a person" with "here is a browser to attach to" would make this
type unusable anywhere the session is already gone — which is most of the
interesting failures.
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class InterventionKind(str, Enum):
    APPROVAL = "approval"
    """Policy needs a decision before an irreversible action."""

    STUCK = "stuck"
    """Progress has stopped. The automation cannot see a way forward."""

    SESSION = "session"
    """The application needs something only a person has — a login, an MFA code,
    an answer to a prompt nobody anticipated."""

    UNKNOWN_STATE = "unknown_state"
    """We are somewhere the artifact does not describe. Distinct from STUCK: the
    automation is not looping, it simply does not recognise where it is."""


class InterventionRequest(BaseModel):
    kind: InterventionKind
    run_id: str
    summary: str = Field(description="One line an operator reads first.")
    detail: str = Field(default="", description="Why we stopped, in full.")
    asked_of_human: str = Field(
        default="",
        description="What the person is actually being asked to DO. Without this "
                    "an operator gets a stack trace and a shrug; the difference "
                    "between 'sign in again and hand control back' and 'approve "
                    "or reject this account opening' is the whole handoff.")

    capability_id: str | None = None
    step_id: str | None = None
    location: str | None = None
    visible_text: list[str] = Field(
        default_factory=list,
        description="What is on screen, redacted. An operator should be able to "
                    "tell what happened without being handed the session.")
    context: dict[str, Any] = Field(default_factory=dict)
    raised_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def render(self) -> str:
        lines = [f"INTERVENTION [{self.kind.value}] {self.summary}"]
        if self.capability_id:
            lines.append(f"  capability {self.capability_id}"
                         f"{' step ' + self.step_id if self.step_id else ''}")
        if self.location:
            lines.append(f"  at         {self.location}")
        if self.detail:
            lines.append(f"  because    {self.detail}")
        if self.asked_of_human:
            lines.append(f"  needed     {self.asked_of_human}")
        if self.visible_text:
            lines.append(f"  on screen  {', '.join(repr(t) for t in self.visible_text[:6])}")
        return "\n".join(lines)
