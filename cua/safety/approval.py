"""Who says yes to an irreversible action, and what exactly they said yes to.

The design decision that matters here is **scope**. An approval is not a mood, it
is a statement about one specific thing:

    lookup_member_balance@1.0.0#create_account

Approving a capability once and letting it run forever is the control that looks
like governance and is not. A locator changes, the artifact is re-recorded, the
version bumps — and the standing approval silently covers a flow nobody reviewed.
Binding the approval to `capability@version#step` means a re-record invalidates it
by construction, which is the behaviour you want and the behaviour nobody
remembers to implement.

`DenyAll` is the default deliberately. An unattended agent should not be able to
open a bank account because nobody configured anything.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ApprovalRequest:
    """What an approver is shown. Everything here is already redacted."""
    run_id: str
    capability_id: str
    capability_version: str
    step_id: str
    step_description: str
    inputs: dict[str, Any] = field(default_factory=dict)

    @property
    def scope(self) -> str:
        """The exact thing being approved. Version is part of it on purpose."""
        return f"{self.capability_id}@{self.capability_version}#{self.step_id}"

    def render(self) -> str:
        args = ", ".join(f"{k}={v!r}" for k, v in self.inputs.items()) or "(no inputs)"
        return (f"IRREVERSIBLE ACTION\n"
                f"  scope   {self.scope}\n"
                f"  step    {self.step_description}\n"
                f"  inputs  {args}\n"
                f"  run     {self.run_id}")


@dataclass(frozen=True)
class Approval:
    granted: bool
    approver: str
    reason: str = ""
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@runtime_checkable
class Approver(Protocol):
    """Anything that can answer an approval request.

    A Protocol rather than a base class for the same reason `Surface` is: the
    interesting implementations are a human at a console, a queue someone polls,
    and a pre-issued token, and none of them want to inherit from each other.
    """
    def review(self, request: ApprovalRequest) -> Approval: ...


class DenyAll:
    """The default. Nothing irreversible happens unless someone configured it to."""

    name = "deny-all"

    def review(self, request: ApprovalRequest) -> Approval:
        return Approval(granted=False, approver=self.name,
                        reason="no approver is configured for this run")


class PreApproved:
    """Approvals issued ahead of time, each naming one exact scope.

    This is the unattended path: a reviewer approves `open_savings_subaccount@
    1.2.0#create_account` in a change ticket, the scope string goes into the job
    configuration, and the run proceeds without a human present. Bump the version
    and the job stops — which is the point.
    """

    name = "pre-approved"

    def __init__(self, scopes: set[str] | list[str], approver: str = "change-ticket") -> None:
        self.scopes = set(scopes)
        self.approver = approver

    def review(self, request: ApprovalRequest) -> Approval:
        if request.scope in self.scopes:
            return Approval(granted=True, approver=self.approver,
                            reason=f"pre-approved scope {request.scope}")
        return Approval(granted=False, approver=self.name,
                        reason=f"no pre-approval covers {request.scope}; "
                               f"approved scopes: {sorted(self.scopes) or '(none)'}")


class ConsoleApprover:
    """A person at a terminal. The human-in-the-loop path, in its simplest form.

    Kept in the repo rather than stubbed because "a human approves it" is a claim
    the brief asks about, and an interface that has never been exercised usually
    turns out not to fit.
    """

    name = "console"

    def __init__(self, stream=None) -> None:
        self._in = stream or sys.stdin

    def review(self, request: ApprovalRequest) -> Approval:
        print("\n" + request.render())
        print("  approve? [y/N] ", end="", flush=True)
        answer = (self._in.readline() or "").strip().lower()
        granted = answer in ("y", "yes")
        return Approval(granted=granted, approver=self.name,
                        reason="approved at console" if granted else "declined at console")
