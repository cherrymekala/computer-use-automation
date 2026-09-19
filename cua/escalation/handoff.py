"""Handing a live session to a person, and taking it back.

The brief asks for escalation that is "not just a TODO". The bar this module sets
itself is a falsifiable claim:

    a person operates the SAME live browser session (same cookies, same tab,
    same page state) and the automation continues from where it paused, with
    whatever the person left behind.

What that rules out, and why:

  * **Alert-and-abandon.** Send a screenshot, log a message, end the run. This is
    what most implementations mean by escalation. For an expired session it
    restates the problem: the person now has to open their own browser, sign in
    and navigate back to where the automation was.
  * **Relaunch with saved cookies.** Closer, and still a different session.
    Everything not in a cookie — a half-filled form, scroll position, an open
    modal, anything in memory — is gone.

The mechanism is the industry one: the browser runs with a remote
debugging port, the human attaches over CDP with **their own connection**, and
that separation is precisely what makes the claim testable. A
`simulate_human_fix()` method on our own surface would prove nothing — same
process, same page object, same state. A second client changing state that our
process then observes is control transfer in the only sense that matters.
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from ..intervention import InterventionRequest


@dataclass(frozen=True)
class Handoff:
    """Everything a person needs in order to take over."""

    request: InterventionRequest
    attach_url: str | None
    """CDP endpoint. None when the browser was not launched with a debugging
    port, in which case control transfer is impossible and the run degrades to
    plain NEEDS_HUMAN — honestly, rather than pretending to offer a takeover."""

    fingerprint: dict[str, str] = field(default_factory=dict)
    """The session's identity BEFORE the handoff. Compared afterwards."""

    deadline_s: float = 300.0

    @property
    def transferable(self) -> bool:
        return self.attach_url is not None

    def render(self) -> str:
        lines = [self.request.render()]
        if self.attach_url:
            lines += [
                "",
                "  TAKE OVER THIS SESSION",
                f"    CDP endpoint   {self.attach_url}",
                f"    current page   {self.fingerprint.get('url', '?')}",
                f"    tab            {self.fingerprint.get('target_id', '?')}",
                "",
                "    Attach with Playwright:",
                f"      browser = pw.chromium.connect_over_cdp({self.attach_url!r})",
                "      page = browser.contexts[0].pages[0]",
                "",
                "    or open the browser window directly — it is the same tab.",
            ]
        else:
            lines += ["", "  (no debugging port: this session cannot be handed over)"]
        return "\n".join(lines)


@dataclass(frozen=True)
class Resume:
    """What came back. `resumed=False` is an ordinary answer, not an error.

    nobody was available, the person declined, the deadline passed.
    An escalation path that can only succeed is one that hangs, and a hang is
    worse than a failure because nobody gets paged for a run still in progress.
    """
    resumed: bool
    by: str = ""
    note: str = ""
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@runtime_checkable
class Operator(Protocol):
    """Whoever answers an escalation. A console, a queue, a person on a rota."""

    name: str

    def take_over(self, handoff: Handoff) -> Resume:
        """Block until the session has been dealt with, or give up.

        Implementations must respect `handoff.deadline_s`. Returning
        `Resume(resumed=False)` after the deadline is correct behaviour; blocking
        forever is not.
        """
        ...


class NoOperator:
    """The default. Escalation is reported and the run ends as NEEDS_HUMAN.

    This is what an unattended job should do, and it is deliberately the default
    so that "nobody configured an operator" cannot silently mean "the automation
    waited five minutes for a person who was never coming".
    """

    name = "none"

    def take_over(self, handoff: Handoff) -> Resume:
        return Resume(resumed=False, by=self.name,
                      note="no operator is configured for this run")


class ConsoleOperator:
    """A person at a terminal, given the endpoint and asked when they are done."""

    name = "console"

    def __init__(self, stream=None) -> None:
        self._in = stream or sys.stdin

    def take_over(self, handoff: Handoff) -> Resume:
        print("\n" + handoff.render())
        if not handoff.transferable:
            return Resume(resumed=False, by=self.name,
                          note="this session cannot be handed over")
        print("\n  press Enter when you have finished, or type 'abort': ", end="",
              flush=True)
        answer = (self._in.readline() or "").strip().lower()
        if answer.startswith("a"):
            return Resume(resumed=False, by=self.name, note="operator aborted the run")
        return Resume(resumed=True, by=self.name, note="operator handed control back")


class CdpOperator:
    """A person, played by a separate CDP client running a scripted takeover.

    This exists so control transfer can be DEMONSTRATED and TESTED without a human
    in the loop, and it is not a shortcut: it connects over the wire as an
    independent Playwright client, drives the same tab, and disconnects. From the
    automation's side it is indistinguishable from a person, which is the whole
    point — a fake that lived inside our own process would be proving nothing.
    """

    name = "scripted-operator"

    def __init__(self, actions, *, label: str = "scripted operator",
                 settle_ms: int = 400) -> None:
        #: Called with the attached Playwright `page`. Whatever a person would do.
        self._actions = actions
        self.label = label
        self.settle_ms = settle_ms
        self.attached_target_id: str | None = None

    def take_over(self, handoff: Handoff) -> Resume:
        if not handoff.transferable:
            return Resume(resumed=False, by=self.name,
                          note="no CDP endpoint was offered")

        # In its own thread, because Playwright's sync API cannot be started
        # inside a thread that already has a driver running — and because a
        # separate client is exactly what this is meant to be. In production the
        # operator is a different process on a different machine; a thread is the
        # smallest thing that keeps the property honest inside one demo.
        import threading

        box: dict[str, object] = {}

        def attach() -> None:
            try:
                box["resume"] = self._attach(handoff)
            except Exception as exc:              # the operator's browser, not ours
                box["resume"] = Resume(resumed=False, by=self.name,
                                       note=f"the operator's session failed: {exc}")

        worker = threading.Thread(target=attach, daemon=True)
        worker.start()
        worker.join(timeout=handoff.deadline_s)
        if worker.is_alive():
            return Resume(resumed=False, by=self.name,
                          note=f"the operator did not respond within "
                               f"{handoff.deadline_s:.0f}s")
        return box.get("resume") or Resume(  # type: ignore[return-value]
            resumed=False, by=self.name, note="the operator returned nothing")

    def _attach(self, handoff: Handoff) -> Resume:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(handoff.attach_url)
            try:
                context = browser.contexts[0]
                page = context.pages[0]
                # Record which tab we actually got, so the test can assert it is
                # the same one the automation was driving rather than a new one.
                try:
                    cdp = context.new_cdp_session(page)
                    self.attached_target_id = cdp.send(
                        "Target.getTargetInfo")["targetInfo"]["targetId"]
                    cdp.detach()
                except Exception:
                    self.attached_target_id = None
                self._actions(page)
                if self.settle_ms:
                    time.sleep(self.settle_ms / 1000)
            finally:
                # Disconnect, never close: closing would take the browser down
                # with it and there would be nothing for the automation to resume
                # into. A human closing the window is a real failure mode, and it
                # should look like one rather than like our own teardown.
                browser.close()
        return Resume(resumed=True, by=self.label,
                      note="operator attached over CDP and handed control back")
