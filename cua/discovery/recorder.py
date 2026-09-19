"""Turning what the model pointed at into something replay can execute forever.

This is the deterministic half of discovery, and it is where the quality of an
artifact actually comes from. The model contributes a `ref` and an intent; every
durable property of the recorded step is produced here, by probing the live
application.

The governing decision is **the model never writes a locator.** Ask a
model for a selector and it returns `#ctl00_txtMemberId_8895e9` — correct at that
instant, broken on the next render, and indistinguishable from a good answer until
replay fails days later. Ask it only to point at `textbox#0` and the locator
becomes a deterministic, testable function of the live page.

And **every fallback is verified before it is written.** For each
candidate the recorder asks the surface two different questions —

    resolve()   does this match exactly one control?
    identify()  is that control the one we actually meant?

A chain of plausible-looking locators that were never executed is precisely why
"self-healing locators" disappoint in practice. Here, every entry in a recorded
chain has been run against the real application while the page was on screen.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..artifact.models import Condition, ConditionKind, Extraction, RiskClass, Step
from ..surface.base import Surface
from ..surface.types import ActionKind, Element, Locator, Observation, Strategy, Target


@runtime_checkable
class SupportsLocatorHints(Protocol):
    """Optional: a surface that can suggest a last-resort native selector.

    Optional because CSS is a web concept and the recorder must stay
    surface-agnostic — a desktop surface simply does not implement this, and the
    chain is one candidate shorter. That is the correct outcome, not a gap.
    """
    def stable_selector(self, ref: str, scope: str = "main") -> str | None: ...


#: Control names that make an action irreversible whatever the model believes.
#: Used only to RAISE a risk classification, never to lower one.
HIGH_RISK_WORDS: tuple[str, ...] = (
    "create", "delete", "remove", "submit", "transfer", "confirm",
    "approve", "pay", "send", "open account", "authorise", "authorize",
)


def escalate_risk(declared: RiskClass, element: Element | None) -> tuple[RiskClass, str | None]:
    """Let the system raise the model's risk claim, never lower it.

    A model's assertion that an action is safe cannot be trusted — through plain
    error, or because the page it is reading told it to say so. This is a blunt
    lexical check and it is meant to be: it is a floor under the model's
    judgement, not a replacement for it. The one-directional design is what makes
    it safe to be blunt, because the worst case is an unnecessary approval prompt.
    """
    if declared is RiskClass.IRREVERSIBLE or element is None:
        return declared, None
    haystack = f"{element.name} {' '.join(element.anchors)}".casefold()
    hit = next((w for w in HIGH_RISK_WORDS if w in haystack), None)
    if hit is None:
        return declared, None
    return RiskClass.IRREVERSIBLE, (
        f"model declared this step safe; control name contains {hit!r}, so the "
        f"recorder raised it to irreversible")


@dataclass
class RecordedStep:
    step: Step
    note: str | None = None
    risk_escalated: bool = False


@dataclass
class Recorder:
    """Builds durable `Step`s from a live surface and a model's choices."""

    surface: Surface
    inputs: dict[str, Any] = field(default_factory=dict)
    """Declared input name -> the concrete value being used for this run.

    Used to parameterise. When the model types the value that belongs to a
    declared input, the recorded step says `${inputs.member_id}` rather than
    `12345` — the difference between a reusable capability and a macro that only
    ever looks up one member.
    """

    output_types: dict[str, str] = field(default_factory=dict)
    """Declared output name -> declared type, so an extraction gets the transform
    the CONTRACT asks for rather than a hard-coded default. A field declared
    `money` must come back as a Decimal; recording `trim` for it would hand the
    caller the string '4,812.55' and satisfy no one."""

    # -- locators -----------------------------------------------------------

    def candidates(self, element: Element, scope: str) -> list[Locator]:
        """Every way we might identify this control, best-survivability first.

        Order is the robustness argument from `Strategy`, made concrete. Note
        that we propose `LABEL_TEXT` even when we cannot know a real `<label for>`
        exists: proposing costs nothing because the probe below settles it, and
        guessing wrong is free while guessing short is not.
        """
        out: list[Locator] = []
        if element.name:
            out.append(Locator(strategy=Strategy.ROLE_NAME, role=element.role,
                               name=element.name))
            out.append(Locator(strategy=Strategy.LABEL_TEXT, name=element.name))
        for anchor in element.anchors:
            out.append(Locator(strategy=Strategy.ANCHOR_RELATIVE, role=element.role,
                               anchor=anchor))
            out.append(Locator(strategy=Strategy.LABEL_TEXT, name=anchor))
        if element.name:
            out.append(Locator(strategy=Strategy.TEXT, text=element.name))
        if isinstance(self.surface, SupportsLocatorHints):
            css = self.surface.stable_selector(element.ref, scope)
            if css:
                out.append(Locator(strategy=Strategy.CSS, css=css))
        return out

    def build_readable_target(self, label: str, scope: str) -> Target | None:
        """A target for "the value next to this label".

        Identical in spirit to `build_target`, and identical in discipline: the
        candidate is probed against the live page and dropped if it does not
        resolve to exactly one thing. The difference is only that a value has no
        `ref` to verify against — uniqueness is all the assurance available, so
        that is the bar.
        """
        for role in ("cell", "gridcell", "rowheader"):
            candidate = Locator(strategy=Strategy.ANCHOR_RELATIVE, role=role,
                                anchor=label, direction="right")
            if self.surface.resolve(Target(scope=scope, primary=candidate)) is not None:
                return Target(scope=scope, primary=candidate, recorded_index=0)
        return None

    def build_target(self, element: Element, scope: str) -> Target | None:
        """Probe each candidate and keep only those that really reach `element`.

        Returns None when nothing works, which is a legitimate and important
        outcome: a control we cannot identify durably is one we must not record a
        step for. Failing here is far cheaper than shipping an artifact that
        cannot be replayed.
        """
        verified = [c for c in self.candidates(element, scope)
                    if self._reaches(c, element, scope)]
        if not verified:
            return None
        return Target(
            scope=scope,
            primary=verified[0],
            fallbacks=verified[1:],
            # Everything in `verified` resolved, so the chain resolves at 0 today.
            # Recording it is what lets replay tell "this is normal" from "this
            # moved" — see the drift discussion in surface/types.py.
            recorded_index=0,
        )

    def _reaches(self, candidate: Locator, element: Element, scope: str) -> bool:
        probe = Target(scope=scope, primary=candidate)
        if self.surface.resolve(probe) is None:
            return False                      # matches nothing, or is ambiguous
        return self.surface.identify(probe) == element.ref   # ...and is the RIGHT one

    # -- values -------------------------------------------------------------

    def parameterise(self, value: str | None) -> str | None:
        """Replace a concrete value with the input reference it came from.

        Longest first, so a run whose member id is `123` and whose branch is
        `12345` cannot have the shorter one eat the longer one's prefix.
        """
        if not value:
            return value
        for name, actual in sorted(self.inputs.items(),
                                   key=lambda kv: len(str(kv[1])), reverse=True):
            text = str(actual)
            if text and text in value:
                value = value.replace(text, f"${{inputs.{name}}}")
        return value

    # -- checkpoints --------------------------------------------------------

    def verify_checkpoint(self, expect: str | None, after: Observation,
                          scope: str) -> tuple[Condition | None, str | None]:
        """Accept the model's proposed checkpoint only if it is true right now.

. A checkpoint that does not hold at record time is one that
        fails on the first replay — and the cheapest possible moment to find that
        out is while the page is still on the screen.
        """
        if not expect:
            return None, None
        needle = re.sub(r"\s+", " ", expect).strip().casefold()
        hay = [re.sub(r"\s+", " ", m).strip().casefold() for m in after.markers]
        hay += [e.name.casefold() for e in after.elements if e.name]
        if any(needle in h for h in hay):
            # Parameterised, like every other place an input value can appear. A
            # real run proposed the member id itself as the checkpoint — a GOOD
            # check ("did we open the right record?") that was silently wrong for
            # every other member until it was parameterised.
            return Condition(kind=ConditionKind.TEXT_PRESENT,
                             text=self.parameterise(expect.strip()),
                             scope=scope), None
        return None, (f"proposed checkpoint {expect!r} was not present after the "
                      f"action, so it was not recorded")

    # -- assembly -----------------------------------------------------------

    def record(self, *, step_id: str, description: str, action: ActionKind,
               element: Element | None, target: Target | None, scope: str,
               value: str | None, risk: RiskClass, expect: str | None,
               after: Observation, output_name: str | None = None) -> RecordedStep:
        """Assemble one `Step` from a target that was built BEFORE the action.

        `target` is passed in rather than built here, and that is not a style
        choice — it is a correctness one. Building it here would probe the
        post-action page, where the control the model clicked no longer exists,
        and every click would come back unrecordable. **A locator has to be
        recorded while its control is still on screen.**
        """
        effective_risk, escalation = escalate_risk(risk, element)
        checkpoint, rejected = self.verify_checkpoint(expect, after, scope)

        step = Step(
            id=step_id,
            # Model-authored prose, and a real run put "for ID 12345" in it.
            description=self.parameterise(description) or description,
            action=action,
            target=target,
            value=self.parameterise(value),
            risk=effective_risk,
            checkpoint=checkpoint,
            extract=(Extraction(output=output_name,
                                transform=self._transform_for(output_name))
                     if output_name and action is ActionKind.READ else None),
        )
        return RecordedStep(step=step, note=escalation or rejected,
                            risk_escalated=escalation is not None)

    def _transform_for(self, output_name: str) -> str:
        declared = self.output_types.get(output_name, "string")
        return {"money": "money", "number": "number", "integer": "number"}.get(
            declared, "trim")
