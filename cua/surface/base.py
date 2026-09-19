"""The Surface protocol — the seam between "how we perceive and act" and
"the recorded flow".

This interface is deliberately tiny. Four methods. Everything above it — the
discovery loop, the replay engine, the safety layer, the escalation path — is
written against these four and knows nothing about browsers.

That is the entire answer to §3.7's question, "what's the seam between how we
perceive/act on a surface and the recorded flow?":

    A recorded artifact is a list of (Action, Target) pairs expressed in roles,
    names and anchors. A Surface is anything that can turn those into effects and
    report what it sees. Adding a desktop surface means writing one class that
    satisfies this protocol against UIA/AX — the schema, the replay engine, the
    error taxonomy and the safety layer are untouched.

What is deliberately NOT here:

  * No `page`, `element_handle`, `selector`, or anything else DOM-shaped.
  * No screenshot method on the protocol proper. Evidence capture is optional
    and surface-specific, so it lives on an optional mixin (`SupportsEvidence`)
    rather than forcing every surface to pretend it can produce a PNG.
  * No LLM anywhere. A Surface perceives and acts; it does not decide.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from .types import Action, ActionResult, Observation, Target


@runtime_checkable
class Surface(Protocol):
    """Something that can be perceived and acted upon."""

    #: Stable identifier for the kind of surface, e.g. "web", "win32".
    #: Recorded in artifacts so a replay can refuse to run a web capability
    #: against a desktop surface.
    surface_id: str

    def observe(self, scope: str = "main") -> Observation:
        """Return the current filtered state of `scope`.

        Implementations must return only interactive controls and short text
        markers — see `Observation`. Filtering is the implementation's job
        because what counts as noise is surface-specific.
        """
        ...

    def act(self, action: Action) -> ActionResult:
        """Perform one action, resolving its Target through the locator chain.

        Must not raise for an expected failure — an unresolvable target is a
        normal outcome and is reported as `ActionResult(ok=False, error=...)`.
        Exceptions are reserved for programmer error.
        """
        ...

    def resolve(self, target: Target) -> tuple[int, int] | None:
        """Resolve a target without acting on it.

        Returns `(chain_index, match_count)` for the first locator that matches
        exactly one control, or None if nothing in the chain resolves. Used by
        checkpoints, by drift detection, and by the recorder when it wants to
        confirm a candidate locator actually works before writing it down.
        """
        ...

    def identify(self, target: Target) -> str | None:
        """Which element does this target resolve to? Returns its `ref`, or None.

        Exists for the recorder, and the distinction from `resolve` is the entire
        point: `resolve` answers "does this match exactly one control", which is
        NOT enough to write a locator down. A candidate can resolve perfectly and
        uniquely — to the wrong control. Recording it would produce an artifact
        that replays cleanly and does the wrong thing, which is the worst failure
        available to this system.

        So the recorder probes each candidate and keeps only those that resolve to
        the control the model actually pointed at.
        """
        ...

    def close(self) -> None:
        ...


@runtime_checkable
class SupportsEvidence(Protocol):
    """Optional: surfaces that can produce a richer failure signal.

    Separate from `Surface` because a headless desktop automation harness may
    have no meaningful screenshot, and the protocol should not lie about what
    every surface can do. Requirement 3.5 asks for "at least one richer signal on
    failure" — this is where that comes from when the surface can provide it.
    """

    def screenshot(self, path: str) -> str | None: ...

    def snapshot_raw(self, scope: str = "main") -> str | None:
        """Unfiltered surface dump, for debugging a locator that should have
        matched and did not. On web this is the full ARIA snapshot."""
        ...
