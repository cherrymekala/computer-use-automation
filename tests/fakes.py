"""A Surface made of scripted screens.

The replay engine's interesting behaviour is its ORDERING — outcomes before
checkpoints, bounded recovery, unclassified failure — and none of that is about
browsers. Testing it against Chromium would make the suite slow, flaky, and
silent about the cases that matter (you cannot easily make a real app produce a
recovery that never clears).

So this exists, and its existence is the argument for the Surface protocol: if
the engine could be tested without a browser only by mocking Playwright, the
abstraction would not be real. It is real, so the engine never learns that its
surface is fictional.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from cua.surface.types import (
    Action,
    ActionKind,
    ActionResult,
    Element,
    Observation,
    Strategy,
    Target,
)


@dataclass(frozen=True)
class Control:
    """A fake control that declares WHICH strategies can reach it.

    Modelling reachability per strategy rather than deriving it from markup is
    what lets a test say "this field has no accessible name, so the chain must
    fall through to the anchor" — the exact property verified against the real
    app in tools/inspect_surface.py.
    """
    role: str
    name: str = ""
    anchor: str = ""
    labelled: bool = False
    text: str = ""
    value: str = ""
    css: str = ""
    enabled: bool = True

    def reachable_by(self, loc) -> bool:
        if loc.strategy is Strategy.ROLE_NAME:
            return bool(self.name) and self.role == loc.role and self.name == loc.name
        if loc.strategy is Strategy.LABEL_TEXT:
            return self.labelled and self.name == loc.name
        if loc.strategy is Strategy.ANCHOR_RELATIVE:
            return (bool(self.anchor) and self.anchor == loc.anchor
                    and (loc.role is None or self.role == loc.role))
        if loc.strategy is Strategy.TEXT:
            return bool(self.text) and self.text == loc.text
        if loc.strategy is Strategy.CSS:
            return bool(self.css) and self.css == loc.css
        return False


@dataclass
class Screen:
    name: str
    location: str = "/app"
    title: str = "Meridian"
    markers: tuple[str, ...] = ()
    controls: tuple[Control, ...] = ()
    blocks_clicks: bool = False
    """An overlay intercepting pointer events: controls underneath still resolve
    and can still be typed into, but clicks land on the overlay instead. Modelled
    as clicks-only because that is what an interstitial actually does, and because
    it is the only way to reach the case that matters — a step whose action never
    committed, on a page that has already passed the previous checkpoint."""

    clickable_anyway: tuple[str, ...] = ()
    """Controls that still work despite `blocks_clicks`, by name. An overlay that
    blocked its OWN dismiss button would be unrecoverable by construction, which
    would make the recovery tests vacuous — the button on top of the modal is
    exactly the thing you can still click."""


Router = Callable[[int, Action, Screen], int]


def advance_on_commit(index: int, action: Action, screen: Screen) -> int:
    """Default navigation model: committing actions move you on, entry does not.

    Typing into a field does not change the page; clicking a button and navigating
    do. That is the behaviour of the target app and of nearly every legacy web
    form, so it is the right default for a test double.
    """
    if action.kind in (ActionKind.CLICK, ActionKind.NAVIGATE):
        return index + 1
    return index


class ScriptedSurface:
    surface_id = "web"

    def __init__(self, screens: list[Screen], router: Router = advance_on_commit) -> None:
        self.screens = screens
        self.index = 0
        self.router = router
        self.acted: list[Action] = []
        self.observations = 0
        self.tab_id = "tab-1"
        self.cookies: set[str] = {"session"}

    # -- the Surface protocol ----------------------------------------------

    @property
    def current(self) -> Screen:
        return self.screens[min(self.index, len(self.screens) - 1)]

    def observe(self, scope: str = "main") -> Observation:
        self.observations += 1
        screen = self.current
        elements = tuple(
            Element(ref=f"{c.role}#{i}", role=c.role, name=c.name, scope=scope,
                    value=c.value or None, enabled=c.enabled,
                    anchors=(c.anchor,) if c.anchor else ())
            for i, c in enumerate(screen.controls)
        )
        readables = tuple((c.anchor, c.value) for c in screen.controls
                          if c.anchor and c.value and c.role in ("cell", "gridcell"))
        return Observation(location=screen.location, title=screen.title,
                           elements=elements, markers=screen.markers,
                           readables=readables, scopes=(scope,))

    def _locate(self, target: Target) -> tuple[Control, int, Strategy] | None:
        found = self._locate_indexed(target)
        return (found[0], found[2], found[3]) if found else None

    def _locate_indexed(self, target: Target) -> tuple[Control, int, int, Strategy] | None:
        for index, loc in enumerate(target.chain()):
            hits = [(i, c) for i, c in enumerate(self.current.controls)
                    if c.reachable_by(loc)]
            if len(hits) == 1:   # ambiguity is failure, same rule as the real surface
                return hits[0][1], hits[0][0], index, loc.strategy
        return None

    def resolve(self, target: Target) -> tuple[int, int] | None:
        found = self._locate(target)
        return (found[1], 1) if found else None

    def identify(self, target: Target) -> str | None:
        """Which control does this reach? The recorder needs this to reject a
        candidate that resolves uniquely to the WRONG control."""
        found = self._locate_indexed(target)
        return f"{found[0].role}#{found[1]}" if found else None

    def stable_selector(self, ref: str, scope: str = "main") -> str | None:
        """Stands in for the web surface's `name=` lookup."""
        _, _, idx = ref.partition("#")
        try:
            control = self.current.controls[int(idx)]
        except (ValueError, IndexError):
            return None
        return control.css or None

    def act(self, action: Action) -> ActionResult:
        self.acted.append(action)

        if action.kind is ActionKind.NAVIGATE:
            self.index = self.router(self.index, action, self.current)
            return ActionResult(ok=True, action=action, duration_ms=1.0)

        assert action.target is not None
        found = self._locate(action.target)
        if found is None:
            return ActionResult(ok=False, action=action, duration_ms=1.0,
                                error="target did not resolve")
        control, idx, via = found

        if (action.kind is ActionKind.CLICK and self.current.blocks_clicks
                and control.name not in self.current.clickable_anyway):
            return ActionResult(ok=False, action=action, resolved_via=via,
                                resolved_index=idx, duration_ms=1.0,
                                error="element is covered by another element")

        # Read the value BEFORE the router runs, then let the router see every
        # action without exception. A fake that quietly exempted reads from
        # navigation could never reproduce "the page changed under us after the
        # last read", which is exactly what the success condition exists to catch.
        read = (control.value or control.text) if action.kind is ActionKind.READ else None
        self.index = self.router(self.index, action, self.current)
        return ActionResult(ok=True, action=action, resolved_via=via,
                            resolved_index=idx, read_value=read, duration_ms=1.0)

    # -- control transfer ---------------------------------------------------

    cdp_endpoint = "cdp://scripted"
    """Stands in for a real debugging port, so the engine's escalation path can be
    exercised without a browser. The REAL proof that a handoff shares one session
    is in tools/escalation_demo.py, over actual CDP."""

    def session_fingerprint(self) -> dict[str, str]:
        return {"url": self.current.location, "target_id": self.tab_id,
                "cookies": ",".join(sorted(self.cookies))}

    def close(self) -> None:
        pass

    # -- test helpers -------------------------------------------------------

    def goto(self, name: str) -> None:
        self.index = next(i for i, s in enumerate(self.screens) if s.name == name)


def screen(name: str, *markers: str, controls: tuple[Control, ...] = (),
           location: str = "/app", blocks_clicks: bool = False,
           clickable_anyway: tuple[str, ...] = ()) -> Screen:
    return Screen(name=name, markers=markers, controls=controls, location=location,
                  blocks_clicks=blocks_clicks, clickable_anyway=clickable_anyway)
