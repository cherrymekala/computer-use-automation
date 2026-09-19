"""The model seam. One method, the same discipline as `Surface` and `Approver`.

Everything above this file speaks in `Decision` objects and knows nothing about
providers, prompts-as-strings, HTTP, or JSON. That matters for three reasons:

1.  **The comparison is a constructor argument.** Running the same discovery on
    Opus 5 and on Sonnet 5 and publishing the difference is worth more than either
    run alone — but only if swapping them is trivial.
2.  **D6 stays enforceable.** There is exactly one module a replay-side import
    could reach to get to a model, and a test asserts it never does.
3.  **The loop is testable without a key.** `ReplayedModel` below satisfies this
    protocol from a recorded transcript, so every branch of the discovery loop —
    including the ones a real model would rarely take — can be tested
    deterministically and for free.

The single method returns a typed `Decision`, not a string. Parsing lives in the
provider implementation, where the provider-specific failure modes are, and never
leaks upward.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from ..artifact.models import RiskClass
from ..surface.types import ActionKind


class Verb(str, Enum):
    """What the model is allowed to do.

    Five of these map exactly onto `ActionKind`; `FINISH` is the loop's own.
    The mapping is deliberately total: there is no verb here that a `Step` cannot
    express, so anything discovery achieves is expressible in an artifact. That
    property is worth more than any convenience verb would be.
    """
    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    READ = "read"
    FINISH = "finish"

    @property
    def action_kind(self) -> ActionKind | None:
        if self is Verb.FINISH:
            return None
        return ActionKind(self.value)


@dataclass(frozen=True)
class Decision:
    """One turn's output. Typed, so a malformed response fails in the provider."""

    verb: Verb
    ref: str | None = None
    """Which control, as an opaque handle from the CURRENT observation.

    Never a locator. The model is not permitted to invent a
    selector, because a model asked for one produces the generated id that works
    exactly once.
    """

    value: str | None = None
    risk: RiskClass = RiskClass.SAFE
    """The model's own assessment. Advisory: the loop may raise it and never
    lowers it."""

    expect_text: str | None = None
    """Proposed checkpoint. Verified against the real post-action observation
    before it is written into the artifact."""

    output_name: str | None = None
    """For READ — which declared output this fills."""

    reasoning: str = ""
    """One line, kept for the discovery transcript. This is what makes a recorded
    artifact reviewable: a human reading the trace can see why each step exists."""

    done_reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def describe(self) -> str:
        bits = [self.verb.value]
        if self.ref:
            bits.append(self.ref)
        if self.value is not None:
            bits.append(repr(self.value))
        if self.risk is RiskClass.IRREVERSIBLE:
            bits.append("[IRREVERSIBLE]")
        return " ".join(bits)


@dataclass(frozen=True)
class Turn:
    """What the model is shown for one decision.

    `observation` is application-controlled text and is treated as untrusted data
    throughout — see the prompt-injection note below.
    """
    goal: str
    observation: str
    history: tuple[str, ...] = ()
    note: str | None = None
    """Feedback from the loop — a rejected checkpoint, an unresolvable ref, a
    repeated action. Giving the model the reason its last decision was refused is
    what turns a stuck loop into a corrected one."""


@runtime_checkable
class ModelClient(Protocol):
    surface_of_origin: str
    """Free-text identifier recorded in the artifact's provenance. A reviewer
    approving an automation is entitled to know which model wrote it."""

    def decide(self, turn: Turn) -> Decision:
        """Choose exactly one action.

        Must raise only for programmer error. A provider that cannot produce a
        well-formed decision should say so through its own retry/repair path and,
        failing that, raise `ModelRefusal` — which the loop treats as a stuck
        condition rather than a crash.
        """
        ...


@runtime_checkable
class SupportsClassification(Protocol):
    """Optional: a model client that can also answer a one-shot typed question.

    Separate from `ModelClient` because the two jobs are genuinely different. The
    discovery loop asks "what should I DO next", over many turns, with a closed
    action vocabulary. Outcome probing asks "what KIND of thing is this screen",
    exactly once, with no action at all — so a client that can only drive the loop
    is still a perfectly good `ModelClient`, and says so by not implementing this.
    """

    def classify(self, prompt: str, tool: dict[str, Any], turn: Turn) -> dict[str, Any]:
        ...


class ModelRefusal(RuntimeError):
    """The model could not produce a usable decision.

    Its own exception type so the loop can tell 'the model gave up' from 'our code
    has a bug' — those need completely different responses, and collapsing them is
    how a discovery harness ends up retrying its own TypeError.
    """
