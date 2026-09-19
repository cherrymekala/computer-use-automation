"""The vocabulary every layer above the surface speaks.

Nothing here mentions the DOM, HTML, CSS or a browser, apart from one clearly
labelled last-resort locator. Everything is role, name, value and scope, which
Windows UIA, macOS AX and Linux AT-SPI all expose too, so a desktop surface can
be a new class rather than a new schema.

Types that get serialised into an artifact are pydantic; types that only live
for the duration of a run are dataclasses.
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
    """Ways to identify a control, ordered by how well each survives a re-render.

    ROLE_NAME survives restyling and DOM restructuring because it is computed
    from semantics, but fails on a control with no accessible name, which in a
    legacy app is most text inputs. LABEL_TEXT needs a real <label for>.
    ANCHOR_RELATIVE finds a control by the text beside it, which is what a person
    does and the only thing that reaches an unnamed input in a table layout. TEXT
    suits links and buttons whose text is their identity. CSS is web-only and a
    last resort; a brittle locator that declares itself brittle beats a failed
    recording.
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

    Tries `primary`, then each fallback, and takes the first that matches exactly
    one control. Two matches counts as failure rather than a guess, because
    silently acting on the first of three is how automation does the wrong thing
    quietly.

    Not self-healing by model. The chain is fixed data resolved the same way every
    time; re-identifying an element with an LLM at replay would put a model back
    in the decision loop.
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
        description="Which position in the chain resolved this target when the "
                    "capability was discovered. Drift is then 'resolved somewhere "
                    "other than where it was recorded' rather than 'did not use "
                    "the primary strategy', which would be wrong: the Member ID "
                    "field has no accessible name, so position 2 winning is its "
                    "normal behaviour.")

    def chain(self) -> list[Locator]:
        return [self.primary, *self.fallbacks]


# ---------------------------------------------------------------------------
# Observation — what the surface tells us is currently there
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Element:
    """One interactive control, as observed right now.

    `ref` is valid only for the observation that produced it. It lets the
    discovery model point at a control without inventing a locator. It is never
    written into an artifact: the recorder turns a ref into a durable `Target`,
    and persisting one would record a pointer into a page that no longer exists.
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

    Filtered on purpose. The raw accessibility tree for the target app runs to
    about 45 lines for a page with four controls, mostly layout-table wrappers
    whose accessible name is the whole page's text.

    Three lists, one for each thing a step can need: `elements` to act on,
    `markers` to assert on, `readables` to read. The third is needed because the
    thing you read is rarely interactive; the savings balance sits in a table cell
    with no accessible name, so without it a READ step has nothing to point at.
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
        """Whether this kind of action can change state on the far side.

        A cheap first filter, not the safety model: a click can be harmless or can
        open an account, so risk is classified per step in the artifact.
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
