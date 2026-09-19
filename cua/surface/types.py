"""The vocabulary every layer above the surface speaks.

The one rule that shapes this whole module: **nothing here may mention the DOM,
HTML, CSS or a browser** — except the explicitly web-specific last-resort locator,
which is labelled as such. Everything else is expressed as `role`, `name`, `value`
and `scope`, because those four concepts exist on every surface we would ever need
to drive:

    web      ARIA role / accessible name          (accessibility tree)
    Windows  ControlType / Name                   (UI Automation)
    macOS    AXRole / AXTitle                     (Accessibility API)
    Linux    AtspiRole / accessible name          (AT-SPI)

If the artifact schema only ever refers to these, then a desktop Surface
implementation is a new class, not a new schema. That is the seam the brief asks
about in §3.7, and it is the reason D2 chose the accessibility tree.

Pydantic vs dataclass here follows the rule: types that get
**serialised into an artifact** are pydantic models (they need validation and JSON
Schema); types that only exist during a run are dataclasses.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Targeting — how we say WHICH control to act on
# ---------------------------------------------------------------------------

class Strategy(str, Enum):
    """Ordered roughly by how well each survives a re-render.

    This ordering is the whole robustness argument, so it is worth being able to
    defend each position:

    ROLE_NAME        The control's semantic identity. Survives restyling, DOM
                     restructuring and class renames, because it is computed from
                     semantics rather than markup. Exists on every surface.
                     Fails when a control has no accessible name — which, in a
                     legacy app, is most text inputs.

    LABEL_TEXT       Ask the surface for "the control labelled X". On web this is
                     a real <label for> association. Slightly narrower than
                     ROLE_NAME but very stable when present.

    ANCHOR_RELATIVE  "The control nearest the text 'Member ID'." This is what a
                     human actually does, and it is the ONLY strategy that reaches
                     an unnamed input in a table-layout app. Verified against our
                     target: the Member ID field has role=textbox and NO name, so
                     ROLE_NAME returns zero matches for it. Generalises to desktop,
                     where "the field to the right of this label" is exactly how
                     you find things in an AX tree.

    TEXT             Match on the control's own visible text. Useful for links and
                     buttons whose text is their identity.

    CSS              WEB-ONLY, LAST RESORT, and recorded with a warning. Included
                     because sometimes nothing else works and a brittle locator
                     that is *declared* brittle is better than a failed recording.
                     Never recorded against a generated id — see Locator.css.
    """
    ROLE_NAME = "role_name"
    LABEL_TEXT = "label_text"
    ANCHOR_RELATIVE = "anchor_relative"
    TEXT = "text"
    CSS = "css"


class Locator(BaseModel):
    """One way of identifying a control. Part of the artifact, so it is pydantic."""
    strategy: Strategy
    role: str | None = Field(
        default=None, description="Semantic role, e.g. 'textbox', 'button', 'link'.")
    name: str | None = Field(
        default=None, description="Accessible name, for ROLE_NAME / LABEL_TEXT.")
    text: str | None = Field(
        default=None, description="Visible text, for TEXT.")
    anchor: str | None = Field(
        default=None, description="Nearby label text, for ANCHOR_RELATIVE.")
    direction: Literal["right", "below", "any"] = Field(
        default="right",
        description="Where the control sits relative to its anchor. 'right' is the "
                    "overwhelmingly common layout for label/field pairs.")
    nth: int = Field(
        default=0, description="Disambiguates when a strategy legitimately matches "
                               "several controls, e.g. rows in a grid.")
    css: str | None = Field(
        default=None,
        description="WEB ONLY, last resort. Must not reference a server-generated "
                    "id — those change per render and would make replay fail on "
                    "the very next run. Prefer a stable attribute such as name=.")
    exact: bool = Field(
        default=True, description="Exact vs substring match on name/text.")

    def describe(self) -> str:
        """One-line human summary, for logs, evidence and artifact review."""
        if self.strategy is Strategy.ROLE_NAME:
            return f"{self.role}[name={self.name!r}]"
        if self.strategy is Strategy.LABEL_TEXT:
            return f"labelled({self.name!r})"
        if self.strategy is Strategy.ANCHOR_RELATIVE:
            return f"{self.role} {self.direction}-of {self.anchor!r}"
        if self.strategy is Strategy.TEXT:
            return f"text({self.text!r})"
        return f"css({self.css!r})"


class Target(BaseModel):
    """A control, identified by an ordered chain of attempts.

    Resolution tries `primary`, then each fallback in order, and takes the first
    that matches **exactly one** control. Ambiguity is treated as failure rather
    than guessed at — silently acting on the first of three matches is how
    automation quietly does the wrong thing.

    Deliberately NOT self-healing by model: the chain is fixed data, resolved the
    same way every time. Re-identifying an element with an LLM at replay time
    would put a model back in the decision loop, which is the one thing this
    system exists to avoid.
    """
    scope: str = Field(
        default="main",
        description="Which frame (web) or window (desktop) the control lives in. "
                    "Our target app does all its work inside an iframe, so this is "
                    "load-bearing rather than decorative.")
    primary: Locator
    fallbacks: list[Locator] = Field(default_factory=list)

    recorded_index: int | None = Field(
        default=None,
        description="Which position in the chain actually resolved this target "
                    "when the capability was DISCOVERED.\n\n"
                    "This is what makes drift detection meaningful. Without it, "
                    "the only available signal is 'did we use the primary "
                    "strategy', which is wrong: our Member ID field has no "
                    "accessible name, so falling through to the anchor at index 2 "
                    "is its NORMAL, correct behaviour. Comparing against index 0 "
                    "would cry drift on every single run.\n\n"
                    "Comparing against what was recorded turns it into a real "
                    "signal: 'this used to resolve at 2 and now resolves at 3' "
                    "means the anchor text changed underneath us — which is "
                    "the kind of change we want to detect.")

    def chain(self) -> list[Locator]:
        return [self.primary, *self.fallbacks]


# ---------------------------------------------------------------------------
# Observation — what the surface tells us is currently there
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Element:
    """One interactive control, as observed right now.

    `ref` is a transient handle valid only for the observation that produced it.
    It exists so the discovery model can say "click e4" without inventing a
    locator. **It is never written into an artifact** — the recorder's job is to
    turn a ref into a durable `Target`. Persisting a ref would be recording a
    pointer into a page that no longer exists.
    """
    ref: str
    role: str
    name: str
    scope: str
    value: str | None = None
    enabled: bool = True
    anchors: tuple[str, ...] = ()   # nearby text that could identify it

    def describe(self) -> str:
        bits = [f"{self.ref}: {self.role}"]
        if self.name:
            bits.append(f'"{self.name}"')
        elif self.anchors:
            bits.append(f"(near: {' | '.join(self.anchors)})")
        if self.value:
            bits.append(f"value={self.value!r}")
        if not self.enabled:
            bits.append("[disabled]")
        return " ".join(bits)


@dataclass(frozen=True)
class Observation:
    """A filtered view of the current surface state.

    FILTERED, deliberately. The raw accessibility tree for our target app is ~45
    lines for a page with four controls, most of it layout-table wrappers whose
    accessible name is the entire page's text concatenated. Handing that to a
    model wastes context and buries the signal.

    So an Observation carries three things and nothing else, one for each thing a
    `Step` can need:

      * `elements`  — interactive controls: what you can ACT on
      * `markers`   — short visible text: what you can ASSERT on
      * `readables` — label/value pairs: what you can READ

    `readables` earns its place because the thing you read is almost never
    interactive. On our target app the savings balance lives in a table cell with
    no accessible name, so it appears in neither of the other two lists in any
    usable form — the model would have nothing to point at, and READ steps would
    be undiscoverable. Presenting it as `Savings = 4812.55` is also how a person
    would describe it.
    """
    location: str                       # URL on web, window identity on desktop
    title: str
    elements: tuple[Element, ...]
    markers: tuple[str, ...]
    readables: tuple[tuple[str, str], ...] = ()
    scopes: tuple[str, ...] = ()        # frames/windows available
    meta: dict[str, Any] = field(default_factory=dict)

    def render(self) -> str:
        """Compact text rendering — this is what the discovery model actually sees."""
        lines = [f"LOCATION: {self.location}", f"TITLE: {self.title}", "", "CONTROLS:"]
        lines += [f"  {e.describe()}" for e in self.elements] or ["  (none)"]
        if self.readables:
            lines += ["", "READABLE VALUES:"]
            lines += [f"  {READABLE_REF}{label}  =  {value}"
                      for label, value in self.readables]
        lines += ["", "VISIBLE TEXT:"]
        lines += [f"  - {m}" for m in self.markers] or ["  (none)"]
        return "\n".join(lines)

    def by_ref(self, ref: str) -> Element | None:
        return next((e for e in self.elements if e.ref == ref), None)

    def readable(self, label: str) -> str | None:
        wanted = label.strip().casefold()
        return next((v for k, v in self.readables if k.strip().casefold() == wanted), None)


#: Prefix marking a ref that names a READABLE VALUE rather than a control.
#: A separate namespace on purpose: "value:Savings" and "cell#17" are different
#: kinds of thing, and letting them share a space would mean a model could point
#: at a control where only a value makes sense.
READABLE_REF = "value:"


# ---------------------------------------------------------------------------
# Actions — what we can do to a surface
# ---------------------------------------------------------------------------

class ActionKind(str, Enum):
    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    READ = "read"
    WAIT_FOR = "wait_for"

    @property
    def mutates(self) -> bool:
        """Whether this action can change state on the far side.

        Used by the safety layer. Note this is about the ACTION KIND only — a
        click can be harmless or can open an account, so the artifact carries a
        separate per-step `risk` classification. This is the cheap first filter,
        not the safety model.
        """
        return self in {ActionKind.CLICK, ActionKind.TYPE, ActionKind.SELECT}


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    target: Target | None = None      # None for NAVIGATE
    value: str | None = None          # text to type, option to select, url to open
    timeout_ms: int = 5_000


@dataclass(frozen=True)
class ActionResult:
    """Outcome of one action against the surface.

    `resolved_via` records WHICH locator in the chain actually matched. That is
    not bookkeeping: if a step that used to resolve on `primary` starts resolving
    on fallback #2, the surface has drifted underneath us. It is the cheapest
    drift signal available and it costs nothing to collect.
    """
    ok: bool
    action: Action
    resolved_via: Strategy | None = None
    resolved_index: int | None = None     # position in the chain, 0 = primary
    read_value: str | None = None         # for READ
    error: str | None = None
    duration_ms: float = 0.0
