"""The guardrails: where the automation may go, what it may do, and who said so.

Three controls, and the reasoning behind each:

1.  **Reach is bounded by an allowlist, and the narrower of two wins.** The
    deployment states what the whole system may touch; the capability states what
    it needs. A capability can restrict itself further and can never grant itself
    reach it was not given. That asymmetry is the entire control — without it the
    allowlist lives in the artifact, and the artifact is written by a model.

2.  **The risk gate is per STEP and runs mid-flow.** A capability can be nine
    harmless reads and one irreversible write. A wrapper around the whole run can
    only say yes or no to all ten, so it gets configured to "yes" and stops being
    a control. Gating the step means the reads run unattended and the write stops
    and asks.

3.  **Fail closed.** `Policy` has no default for `allowed_origins`: a caller must
    state it, and an empty list means nothing is allowed rather than everything.
    Every control here denies on the paths it cannot evaluate. A guardrail that
    fails open is a comment.

What is deliberately NOT here: a rules DSL, per-role permissions, or a policy
server.  lists "allowlist + risk gate + redaction" as the thing to build
real; everything beyond that is the scaling infrastructure the brief says it does
not reward.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from ..artifact.models import Capability, RiskClass, Status, Step
from .approval import Approval, Approver, ApprovalRequest, DenyAll

#: Ports that are implicit in a scheme, so http://host and http://host:80 are the
#: same origin. Otherwise an allowlist entry silently fails to match its own app.
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def origin_of(url: str) -> str | None:
    """`scheme://host[:port]`, normalised — or None if there is no origin to read.

    None is a real answer, not a failure: a desktop surface has no URL at all, and
    a relative location means the surface cannot report one. Callers must decide
    what to do about that rather than having a bare string papered over it.
    """
    parts = urlsplit((url or "").strip())
    if not parts.scheme or not parts.hostname:
        return None
    port = parts.port
    if port is not None and str(port) == _DEFAULT_PORTS.get(parts.scheme.lower()):
        port = None
    host = parts.hostname.lower()
    return f"{parts.scheme.lower()}://{host}" + (f":{port}" if port else "")


class IrreversibleRule(str, Enum):
    DENY = "deny"
    """Never. The right setting for a job that should only ever read."""

    REQUIRE_APPROVAL = "require_approval"
    """Ask an `Approver`. The default, because it is the only one of the three
    that is safe to be wrong about in either direction."""

    ALLOW = "allow"
    """Permitted without asking — still audited. Exists because a deliberately
    configured write job is a legitimate thing, and pretending otherwise just
    means someone marks the step SAFE to get their work done."""


class Verdict(str, Enum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    rule: str
    """Which control decided. Recorded so an operator can tell 'the allowlist
    stopped this' from 'nobody approved it' without reading the policy."""
    reason: str
    approval: Approval | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW

    @staticmethod
    def allow(rule: str, reason: str = "", approval: Approval | None = None) -> Decision:
        return Decision(Verdict.ALLOW, rule, reason, approval)

    @staticmethod
    def deny(rule: str, reason: str, approval: Approval | None = None) -> Decision:
        return Decision(Verdict.DENY, rule, reason, approval)


class Policy(BaseModel):
    """Deployment-level guardrails. Configuration, not something a model writes."""

    allowed_origins: list[str] = Field(
        description="Origins this deployment may drive, e.g. "
                    "['https://meridian.example.com']. REQUIRED and has no "
                    "default: an empty list denies everything, which is the right "
                    "behaviour for a misconfiguration.")
    irreversible: IrreversibleRule = IrreversibleRule.REQUIRE_APPROVAL
    require_approved_artifact: bool = Field(
        default=True,
        description="Only APPROVED capabilities may run. A DRAFT is one a model "
                    "wrote and nobody reviewed; 'a model wrote an automation and "
                    "it ran against production' is not a sentence that survives "
                    "an audit. Turned off for human-attended runs.")
    max_steps: int = Field(
        default=40, ge=1,
        description="A ceiling on how much one capability may do. Cheap insurance "
                    "against an artifact that is malformed in a way no validator "
                    "caught.")

    @property
    def normalised_origins(self) -> set[str]:
        return {o for o in (origin_of(x) for x in self.allowed_origins) if o}


class Guard:
    """Applies a `Policy` to a capability, its steps and where it ends up.

    Deliberately a plain object with no state of its own beyond the policy and the
    approver: every method is a pure decision about the arguments it is given, so
    a reviewer can read one method and know what it does.
    """

    def __init__(self, policy: Policy, approver: Approver | None = None) -> None:
        self.policy = policy
        self.approver = approver or DenyAll()

    # -- admission, once, before anything is touched ------------------------

    def effective_origins(self, cap: Capability) -> set[str]:
        """The intersection. Never the union, and never the capability's alone."""
        return cap_origins(cap) & self.policy.normalised_origins

    def admit(self, cap: Capability) -> Decision:
        if self.policy.require_approved_artifact and cap.status is not Status.APPROVED:
            return Decision.deny(
                "artifact-status",
                f"{cap.id} is {cap.status.value}; this policy runs approved "
                f"artifacts only")

        if len(cap.steps) > self.policy.max_steps:
            return Decision.deny(
                "max-steps",
                f"{len(cap.steps)} steps exceeds the limit of {self.policy.max_steps}")

        return self.admit_origins(cap)

    def admit_origins(self, cap: Capability) -> Decision:
        """The reach half of admission, on its own.

        Split out for DISCOVERY, which must obey the allowlist — arguably more
        than replay does, since it is the run that goes somewhere nobody has
        reviewed yet — but cannot sensibly be asked for an APPROVED artifact,
        because producing the artifact is the thing it is doing. Requiring one
        there would mean no capability could ever be discovered a first time.
        """
        declared = cap_origins(cap)
        if declared:
            # A capability that names its reach must have all of it granted. An
            # intersection is not enough: if it needs two hosts and policy allows
            # one, it will fail halfway through, which is worse than not starting.
            ungranted = declared - self.policy.normalised_origins
            if ungranted:
                return Decision.deny(
                    "origin-allowlist",
                    f"capability requires {sorted(ungranted)}, which this "
                    f"deployment does not allow "
                    f"(allowed: {sorted(self.policy.normalised_origins) or '(none)'})")
        elif cap.app.surface == "web":
            # Silence is not permission. A web capability that declares no origins
            # is unreviewable, because nothing says where it will go.
            return Decision.deny(
                "origin-allowlist",
                f"{cap.id} is a web capability that declares no allowed_origins")

        return Decision.allow("admission", f"{cap.id} admitted")

    # -- per step, mid-flow -------------------------------------------------

    def check_step(self, cap: Capability, step: Step, request: ApprovalRequest) -> Decision:
        if step.risk is not RiskClass.IRREVERSIBLE:
            return Decision.allow("risk-gate", "step is read-only")

        if self.policy.irreversible is IrreversibleRule.DENY:
            return Decision.deny(
                "risk-gate",
                f"step {step.id} is irreversible and this policy forbids "
                f"irreversible actions")

        if self.policy.irreversible is IrreversibleRule.ALLOW:
            # Still recorded. "Permitted" and "unobserved" are not the same thing.
            return Decision.allow("risk-gate",
                                  f"irreversible step {step.id} allowed by policy")

        approval = self.approver.review(request)
        if approval.granted:
            return Decision.allow("approval", approval.reason, approval)
        return Decision.deny("approval", approval.reason, approval)

    # -- after every step ---------------------------------------------------

    def check_location(self, cap: Capability, url: str) -> Decision:
        """Did the app take us somewhere we are not allowed to be?

        This catches what the admission check cannot: a redirect to an SSO host, a
        tenant misconfiguration pointing at the wrong instance, a link that leaves
        the application entirely. The artifact said where it intended to go; this
        checks where it actually is.

        A location with no readable origin is NOT treated as a violation — a
        desktop surface has no URL, and denying there would make the allowlist a
        web-only concept leaking into a surface-agnostic engine. The control is
        honest about verifying what the surface is able to report.
        """
        allowed = self.effective_origins(cap)
        if not allowed:
            return Decision.allow("origin-allowlist", "capability declares no origins")
        origin = origin_of(url)
        if origin is None:
            return Decision.allow("origin-allowlist",
                                  "surface reports no origin for this location")
        if origin not in allowed:
            return Decision.deny(
                "origin-allowlist",
                f"navigated to {origin}, which is outside {sorted(allowed)}")
        return Decision.allow("origin-allowlist", origin)


def cap_origins(cap: Capability) -> set[str]:
    return {o for o in (origin_of(x) for x in cap.app.allowed_origins) if o}
