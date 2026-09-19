"""Evaluating a `Condition` against a live Surface.

A `Condition` is the only way anything in this system asks "is something true about
the screen right now?" — checkpoints, outcome rules and the overall success
assertion all go through here. One evaluator, one set of semantics.

Two decisions worth defending:

1.  **It only uses the Surface protocol.** Text is matched against what
    `observe()` reports — markers, control names, control values — and never
    against `innerText` or any other web concept. That is what keeps a condition
    written for the web app meaningful when the same flow is driven through
    UIA or AX. If this file imported a browser, D2 would be decoration.

2.  **One observation per scope per step, cached.** The outcome rules and the
    checkpoint of a single step must be judged against the SAME screen. If each
    check re-observed, a page that finishes loading between the two would produce
    a result no one can reproduce — the worst kind of flake, because the logs
    show two mutually contradictory readings of one moment.
"""
from __future__ import annotations

import re

from ..artifact.models import PARAM_REF, Condition, ConditionKind
from ..surface.base import Surface
from ..surface.types import Observation


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _haystack(obs: Observation) -> tuple[str, ...]:
    """Everything on this screen that a text condition may match against.

    Deliberately assembled from the Observation rather than from a page dump.
    Control names are included because in a legacy app the state signal is often
    a button that only appears in one state ("Acknowledge", "Return to Search"),
    not a paragraph of text.
    """
    parts: list[str] = [obs.title, *obs.markers]
    for el in obs.elements:
        if el.name:
            parts.append(el.name)
        if el.value:
            parts.append(el.value)
    return tuple(_normalise(p) for p in parts if p)


class Sensor:
    """Answers conditions about the current screen, with a per-step cache.

    `invalidate()` is called by the engine after every action. Nothing else may
    clear the cache — the point is that within one step, every question is
    answered about one moment in time.
    """

    def __init__(self, surface: Surface, values: dict | None = None) -> None:
        self._surface = surface
        self._cache: dict[str, Observation] = {}
        # A condition can reference an input — `${inputs.member_id}` — because the
        # strongest checkpoint after a search is "the record I asked for is on
        # screen", not "a record is on screen". A real discovery run proposed
        # exactly that and the literal id was baked in, which made the artifact
        # silently wrong for every other member.
        self._values = values or {}

    def invalidate(self) -> None:
        self._cache.clear()

    def observe(self, scope: str = "main") -> Observation:
        if scope not in self._cache:
            self._cache[scope] = self._surface.observe(scope)
        return self._cache[scope]

    def holds(self, cond: Condition) -> bool:
        """True if the condition is currently satisfied.

        Never raises. A condition that cannot be evaluated — a frame that has not
        loaded, a scope that does not exist — is reported as NOT holding, which is
        the safe reading: "I could not confirm this" and "this is false" lead to
        the same correct behaviour (do not proceed as if the checkpoint passed).
        """
        try:
            return self._holds(cond)
        except Exception:
            return False

    def _holds(self, cond: Condition) -> bool:
        if cond.kind in (ConditionKind.TEXT_PRESENT, ConditionKind.TEXT_ABSENT):
            found = self._text_present(cond)
            return found if cond.kind is ConditionKind.TEXT_PRESENT else not found

        if cond.kind in (ConditionKind.ELEMENT_PRESENT, ConditionKind.ELEMENT_ABSENT):
            assert cond.target is not None  # guaranteed by Condition's validator
            resolved = self._surface.resolve(cond.target) is not None
            return resolved if cond.kind is ConditionKind.ELEMENT_PRESENT else not resolved

        if cond.kind is ConditionKind.LOCATION_MATCHES:
            assert cond.pattern is not None
            return re.search(cond.pattern, self.observe(cond.scope).location) is not None

        return False

    def _text_present(self, cond: Condition) -> bool:
        needle = _normalise(self.substitute(cond.text or ""))
        hay = _haystack(self.observe(cond.scope))
        # Substring by default. Exact matching would make an artifact break when a
        # tenant renders "No member found." with a full stop — see the same
        # reasoning behind lenient anchor matching in surface/web.py.
        return any(h == needle for h in hay) if cond.exact else any(needle in h for h in hay)

    def substitute(self, text: str) -> str:
        return PARAM_REF.sub(lambda m: str(self._values.get(m.group(1), "")), text)

    def explain(self, cond: Condition) -> str:
        """Why a condition did not hold — for the failure record.

        A checkpoint failure that says only "text_present('Member Detail') was
        false" sends someone to a browser to find out what WAS on screen. Saying
        what was actually there instead usually ends the investigation on the spot.
        """
        obs = self.observe(cond.scope)
        seen = ", ".join(repr(m) for m in obs.markers[:8]) or "(no text)"
        controls = ", ".join(f"{e.role}:{e.name or '?'}" for e in obs.elements[:8]) or "(none)"
        return (f"{cond.describe()} did not hold in scope {cond.scope!r} "
                f"at {obs.location} — visible text: {seen}; controls: {controls}")
