"""The seam between perceiving a surface and the recorded flow.

Five methods, and everything above them (discovery, replay, safety, escalation)
is written against these and knows nothing about browsers. A recorded artifact is
a list of actions and targets expressed in roles, names and anchors; a Surface is
anything that can turn those into effects and report what it sees. Adding a
desktop surface means one new class against UIA or AX.

No `page`, `element_handle` or `selector` here. Screenshots live on an optional
mixin rather than forcing every surface to pretend it can produce a PNG. And no
model: a Surface perceives and acts, it does not decide.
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

        Only interactive controls and short text markers. Filtering is the
        implementation's job because what counts as noise is surface-specific.
        """
        ...

    def act(self, action: Action) -> ActionResult:
        """Perform one action, resolving its Target through the locator chain.

        An unresolvable target is a normal outcome and comes back as
        `ActionResult(ok=False, error=...)`. Exceptions are for programmer error.
        """
        ...

    def resolve(self, target: Target) -> tuple[int, int] | None:
        """Resolve a target without acting on it.

        Returns `(chain_index, match_count)` for the first locator matching
        exactly one control, or None. Used by checkpoints, drift detection, and
        the recorder confirming a candidate before writing it down.
        """
        ...

    def identify(self, target: Target) -> str | None:
        """Which element does this target resolve to? Returns its `ref`, or None.

        `resolve` only answers "does this match exactly one control", which is not
        enough to write a locator down: a candidate can match uniquely and still
        match the wrong control, giving an artifact that replays cleanly into the
        wrong box. The recorder uses this to keep only candidates that reach the
        control it meant.
        """
        ...

    def close(self) -> None:
        ...


@runtime_checkable
class SupportsEvidence(Protocol):
    """Optional: surfaces that can produce a richer failure signal.

    Separate from `Surface` because a headless desktop harness may have no
    meaningful screenshot, and the protocol should not claim otherwise.
    """

    def screenshot(self, path: str) -> str | None: ...

    def snapshot_raw(self, scope: str = "main") -> str | None:
        """Unfiltered surface dump, for debugging a locator that should have
        matched and did not. On web this is the full ARIA snapshot."""
        ...
