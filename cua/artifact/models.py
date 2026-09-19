"""The capability artifact — the focal point of this system.

The brief names the artifact schema as central twice, so the shape here is
argued rather than assembled. The governing idea:

    An artifact is a CAPABILITY CONTRACT, not a recorded macro.

A calling agent must be able to answer "what does this do, what does it need,
what do I get back, and can I trust it?" without reading a single step. A human
reviewer must be able to approve it from a diff. Those two audiences drive every
decision below.

Five properties worth defending, each of which most step-list designs lack:

1.  **Outcomes are DATA, not code.**  `OutcomeRule` encodes "if you see this,
    it means that, and it is this class of thing". Adding a newly-discovered
    business outcome is an artifact edit reviewable in a pull request, not a
    change to the replay engine. The engine knows how to *classify*; it does not
    know what "no such member" means.

2.  **Risk is per STEP, not per capability.**  A capability can be nine harmless
    reads and one irreversible write. Classifying the whole thing as "risky"
    would gate the reads pointlessly; classifying it as "safe" would let the
    write through. Neither is acceptable, so the classification lives where the
    action does.

3.  **Sensitivity is declared on inputs.**  Redaction is then derived from the
    schema rather than remembered at each log site. A developer cannot forget to
    redact a field they never had to think about.

4.  **The app binding is keyed on VENDOR, not tenant.**  Hundreds of tenants run
    the same vendor product. Keying on the product and layering tenant overrides
    is what stops this becoming "re-record it per institution" (see overrides.py).

5.  **Provenance is part of the artifact.**  Which model discovered it, from what
    goal, on what date, in which run. A reviewer approving unattended execution
    of a UI automation in a bank is entitled to know where it came from.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..surface.types import ActionKind, Target

SCHEMA_VERSION = "1.0"


# ---------------------------------------------------------------------------
# Conditions — the one way this system says "something is true about the screen"
# ---------------------------------------------------------------------------

class ConditionKind(str, Enum):
    TEXT_PRESENT = "text_present"
    TEXT_ABSENT = "text_absent"
    ELEMENT_PRESENT = "element_present"
    ELEMENT_ABSENT = "element_absent"
    LOCATION_MATCHES = "location_matches"


class Condition(BaseModel):
    """Something observable and testable.

    Deliberately ONE type used for three jobs — checkpoints, outcome matching and
    the overall success condition — because they are the same question asked at
    different moments. Three near-identical types would be three places to fix a
    bug.

    Note there is no `kind: "always"` and no scripting hook. A condition can only
    assert on what the Surface protocol can report, which keeps artifacts
    portable across surfaces and keeps arbitrary code out of a data file that a
    reviewer is expected to trust.
    """
    kind: ConditionKind
    text: str | None = Field(
        default=None, description="Text to look for, for TEXT_PRESENT / TEXT_ABSENT.")
    target: Target | None = Field(
        default=None, description="Control to look for, for ELEMENT_* kinds.")
    pattern: str | None = Field(
        default=None, description="Regex, for LOCATION_MATCHES.")
    scope: str = Field(default="main", description="Frame/window to evaluate in.")
    exact: bool = Field(default=False, description="Exact vs substring text match.")

    @model_validator(mode="after")
    def _needs_its_payload(self) -> Condition:
        if self.kind in (ConditionKind.TEXT_PRESENT, ConditionKind.TEXT_ABSENT) and not self.text:
            raise ValueError(f"{self.kind.value} requires `text`")
        if self.kind in (ConditionKind.ELEMENT_PRESENT, ConditionKind.ELEMENT_ABSENT) and not self.target:
            raise ValueError(f"{self.kind.value} requires `target`")
        if self.kind is ConditionKind.LOCATION_MATCHES and not self.pattern:
            raise ValueError("location_matches requires `pattern`")
        return self

    def describe(self) -> str:
        if self.kind in (ConditionKind.TEXT_PRESENT, ConditionKind.TEXT_ABSENT):
            return f"{self.kind.value}({self.text!r})"
        if self.kind is ConditionKind.LOCATION_MATCHES:
            return f"location~{self.pattern!r}"
        return f"{self.kind.value}({self.target.primary.describe() if self.target else '?'})"


# ---------------------------------------------------------------------------
# The error taxonomy, as data
# ---------------------------------------------------------------------------

class OutcomeClass(str, Enum):
    """Borrowed from RPA, which has had fifteen years to get this wrong and then
    right.

    The distinction that matters, and the one the brief calls "the most common
    design mistake here": a BUSINESS_OUTCOME is an ANSWER. "No such member" is
    not a crash — it is the result, and the caller needs it. Retrying cannot
    change it, so retrying is not just useless but actively misleading.
    """

    BUSINESS_OUTCOME = "business_outcome"
    """A legitimate result the caller asked for and needs. Not an error.
    Replay returns SUCCESS-with-outcome, not failure. Never retried."""

    RECOVERABLE = "recoverable"
    """A known transient or nuisance condition the automation can handle itself —
    an interstitial to dismiss, a slow load to wait out. Recovery is bounded and
    declared; unbounded retry is how an automation hangs forever."""

    HARD_FAILURE = "hard_failure"
    """Stop. Preserve evidence. Return something debuggable. No human can fix it
    in-session (an application error, a broken upstream)."""

    NEEDS_HUMAN = "needs_human"
    """Stop, but a person COULD resolve this in the live session — an expired
    login, an unexpected approval prompt. Routes to escalation rather than
    failure. Splitting this out of HARD_FAILURE is what makes the escalation
    path a first-class outcome instead of an exception handler."""


class RecoveryAction(str, Enum):
    DISMISS = "dismiss"          # click something to clear an overlay
    WAIT_RETRY = "wait_retry"    # wait, then re-attempt the step
    RELOAD = "reload"            # re-navigate and re-attempt


class Recovery(BaseModel):
    """How to handle a RECOVERABLE condition. Bounded by construction."""
    action: RecoveryAction
    target: Target | None = Field(
        default=None, description="What to click, for DISMISS.")
    wait_ms: int = Field(default=1_500, ge=0, le=30_000)
    max_attempts: int = Field(
        default=2, ge=1, le=5,
        description="Hard-capped. A recovery that needs more than a few attempts "
                    "is not a recovery, it is a hang.")


class OutcomeRule(BaseModel):
    """'If you see THIS, it means THAT, and it is THIS CLASS of thing.'

    This is the piece that keeps domain knowledge out of the engine. The engine
    can classify anything; only the artifact knows that the text "No member found"
    means MEMBER_NOT_FOUND and that this is an answer rather than a failure.
    """
    when: Condition
    classify: OutcomeClass
    code: str = Field(
        description="Stable machine-readable code for the caller, e.g. "
                    "MEMBER_NOT_FOUND. Callers branch on this, so it is part of "
                    "the contract and changing it is a breaking change.")
    message: str | None = Field(
        default=None, description="Human-readable explanation for logs and operators.")
    recovery: Recovery | None = None

    @model_validator(mode="after")
    def _recovery_only_for_recoverable(self) -> OutcomeRule:
        if self.recovery and self.classify is not OutcomeClass.RECOVERABLE:
            raise ValueError("`recovery` is only meaningful for RECOVERABLE outcomes")
        if self.classify is OutcomeClass.RECOVERABLE and not self.recovery:
            raise ValueError("a RECOVERABLE outcome must say HOW to recover")
        return self

    @field_validator("code")
    @classmethod
    def _shouty_snake(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", v):
            raise ValueError("code must be SHOUTY_SNAKE_CASE, e.g. MEMBER_NOT_FOUND")
        return v


# ---------------------------------------------------------------------------
# Typed parameters
# ---------------------------------------------------------------------------

class Sensitivity(str, Enum):
    """Drives redaction automatically. See the class docstring, point 3."""
    PUBLIC = "public"       # safe to log
    INTERNAL = "internal"   # business data, not personal
    PII = "pii"             # identifies a person — redact in logs and evidence
    SECRET = "secret"       # credentials/tokens — never logged, never persisted


ParamType = Literal["string", "integer", "number", "boolean", "money", "date"]


class InputParam(BaseModel):
    name: str
    type: ParamType
    description: str = Field(
        description="Written for the CALLING AGENT, not the developer. This is "
                    "what an LLM reads when deciding whether this capability "
                    "does what it needs.")
    required: bool = True
    pattern: str | None = Field(
        default=None,
        description="Regex the value must match. Validated BEFORE the browser "
                    "opens — rejecting a malformed member id costs nothing, "
                    "discovering it six steps into a UI flow costs a session.")
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    example: Any | None = Field(
        default=None,
        description="Shown to calling agents via tool_schema. Note this is "
                    "PUBLISHED: an example on a PII or SECRET input must be "
                    "obviously synthetic, or simply omitted. Redaction cannot "
                    "help here — the example is part of the declaration, not a "
                    "value from a run, so nothing at runtime knows it is real.")

    @field_validator("name")
    @classmethod
    def _identifier(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", v):
            raise ValueError("input names must be lower_snake_case identifiers")
        return v


class OutputField(BaseModel):
    name: str
    type: ParamType
    description: str
    required: bool = Field(
        default=True,
        description="If required and the extraction yields nothing, replay fails "
                    "rather than silently returning a null the caller will treat "
                    "as an answer.")
    sensitivity: Sensitivity = Sensitivity.INTERNAL


class Extraction(BaseModel):
    """What a READ step does with what it read."""
    output: str = Field(description="Name of the declared output this fills.")
    transform: Literal["text", "number", "money", "trim"] = "trim"


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

class RiskClass(str, Enum):
    SAFE = "safe"
    """Reads and navigation. Reversible, idempotent, no side effects."""

    IRREVERSIBLE = "irreversible"
    """Creates, modifies or destroys something on the far side. Cannot be undone
    by re-running. Gated by policy — see cua/safety."""


PARAM_REF = re.compile(r"\$\{inputs\.([a-z][a-z0-9_]*)\}")


class Step(BaseModel):
    id: str = Field(description="Stable within the capability. Tenant overrides "
                                "patch steps BY ID, so renaming one is a breaking "
                                "change to every override that targets it.")
    description: str = Field(
        description="One line, human-readable. This is what a reviewer reads in "
                    "a diff when deciding whether to approve the capability.")
    action: ActionKind
    target: Target | None = None
    value: str | None = Field(
        default=None,
        description="Literal text, or a parameter reference like "
                    "${inputs.member_id}. References are resolved at replay time "
                    "and validated at load time.")
    risk: RiskClass = RiskClass.SAFE
    timeout_ms: int = Field(default=5_000, ge=100, le=120_000)

    checkpoint: Condition | None = Field(
        default=None,
        description="Asserted AFTER the action. The brief's glossary: 'a condition "
                    "you assert to confirm you actually reached the state you "
                    "expected, rather than assuming the click worked.' Without "
                    "this, a failed click is only noticed several steps later, "
                    "somewhere unrelated and much harder to debug.")

    outcomes: list[OutcomeRule] = Field(
        default_factory=list,
        description="Checked BEFORE the checkpoint. A recognised outcome is not a "
                    "checkpoint failure — 'no such member' should be reported as "
                    "an answer, not as 'expected Member Detail, did not find it'.")

    extract: Extraction | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Step:
        if self.action is not ActionKind.NAVIGATE and self.target is None:
            raise ValueError(f"step {self.id}: {self.action.value} requires a target")
        if self.action is ActionKind.NAVIGATE and not self.value:
            raise ValueError(f"step {self.id}: navigate requires a value (the destination)")
        if self.extract and self.action is not ActionKind.READ:
            raise ValueError(f"step {self.id}: only READ steps can extract")
        return self

    def param_refs(self) -> set[str]:
        return set(PARAM_REF.findall(self.value or ""))


# ---------------------------------------------------------------------------
# App binding and provenance
# ---------------------------------------------------------------------------

class AppBinding(BaseModel):
    """What this capability runs against.

    `vendor` + `product_version` are the reuse key. `tenant` is None on a base
    artifact and set only on an override. That asymmetry is the whole multi-tenant
    design in two fields — see overrides.py.
    """
    surface: str = Field(
        default="web",
        description="Which Surface implementation this needs. Replay refuses to "
                    "run a web capability against a desktop surface rather than "
                    "failing confusingly six steps in.")
    vendor: str = Field(description="The vendor product, e.g. 'meridian-core-banking'.")
    product_version: str
    tenant: str | None = Field(
        default=None,
        description="None on a base artifact. Set only on a tenant override.")
    entry_point: str = Field(description="Where the flow starts, e.g. '/app'.")
    allowed_origins: list[str] = Field(
        default_factory=list,
        description="Capability-scoped allowlist. Narrower than the global policy, "
                    "never wider — a capability can restrict itself further but "
                    "cannot grant itself reach.")


class Provenance(BaseModel):
    """Where this artifact came from. Part of what makes it reviewable."""
    discovered_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    goal: str = Field(description="The natural-language goal that produced it.")
    model: str | None = None
    run_id: str | None = None
    steps_explored: int | None = Field(
        default=None,
        description="How many actions discovery took before succeeding. A flow "
                    "recorded in 6 steps after 40 attempts is worth reviewing "
                    "more carefully than one found in 7.")


class Status(str, Enum):
    DRAFT = "draft"
    """Just discovered. Replayable by a human on demand, never unattended."""

    APPROVED = "approved"
    """A reviewer has signed it off. Only approved capabilities may be invoked
    unattended by an agent. This is a governance control, not a feature — in a
    regulated institution 'a model wrote an automation and it ran in production'
    is not an acceptable sentence."""


# ---------------------------------------------------------------------------
# The capability
# ---------------------------------------------------------------------------

class Capability(BaseModel):
    """A reusable, reviewable, agent-invocable unit of work."""

    schema_version: str = SCHEMA_VERSION
    id: str = Field(description="Stable identifier, e.g. 'lookup_member_balance'.")
    version: str = Field(
        default="1.0.0",
        description="Semver. MAJOR changes when the input/output contract changes, "
                    "because that is what breaks callers. Changing a locator is a "
                    "PATCH — the contract is unaffected.")
    name: str
    description: str = Field(
        description="Written for the calling agent. This is the tool description "
                    "an LLM reads when choosing a capability, so it states what "
                    "the capability does AND when to use it.")
    status: Status = Status.DRAFT

    app: AppBinding
    inputs: list[InputParam] = Field(default_factory=list)
    outputs: list[OutputField] = Field(default_factory=list)
    steps: list[Step]
    outcomes: list[OutcomeRule] = Field(
        default_factory=list,
        description="Conditions that can occur at ANY step, checked after every "
                    "one of them.\n\n"
                    "This split exists because the two kinds of outcome have "
                    "genuinely different scope. 'No member found' is meaningful "
                    "only after the search step, so it belongs to that step. A "
                    "session expiry, an application error or a maintenance "
                    "interstitial can land on any page at any moment, and "
                    "declaring them step-by-step would mean repeating them on "
                    "every step — which the duplicate-code validator correctly "
                    "rejects, and which would make adding a step a chance to "
                    "silently lose an error class.\n\n"
                    "Step-level rules are matched FIRST, so a step can still give "
                    "a local meaning to something the capability handles "
                    "generically.")

    resume_from: str | None = Field(
        default=None,
        description="Step id a run restarts from after a human has taken over the "
                    "session, instead of just re-running the step that stopped.\n\n"
                    "Needed because a person's fix can REWIND the application. "
                    "Signing back in after an expiry lands them on a fresh search "
                    "form, which means the member id the automation typed three "
                    "steps ago is gone — re-running only the failed step would "
                    "submit an empty form. The automation cannot know how far the "
                    "fix reset things, so the artifact declares it, the same way "
                    "outcomes and recovery are declared rather than inferred.\n\n"
                    "Default (None) re-runs only the step that stopped, which is "
                    "correct when the fix was local — dismissing a dialog, "
                    "approving a prompt. Steps re-run this way are re-gated, so an "
                    "irreversible one cannot slip through a second time.")

    success: Condition = Field(
        description="The overall 'did this actually work' assertion, checked after "
                    "the last step. Per-step checkpoints catch a wrong turn early; "
                    "this catches arriving somewhere plausible but wrong.")
    provenance: Provenance | None = None

    @field_validator("id")
    @classmethod
    def _identifier(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", v):
            raise ValueError("capability id must be lower_snake_case")
        return v

    @field_validator("version")
    @classmethod
    def _semver(cls, v: str) -> str:
        if not re.fullmatch(r"\d+\.\d+\.\d+", v):
            raise ValueError("version must be semver, e.g. 1.2.0")
        return v

    @model_validator(mode="after")
    def _internally_consistent(self) -> Capability:
        """Catch at LOAD time what would otherwise be a runtime surprise.

        Every check here is something that would fail mid-flow, in a browser,
        after several seconds — and be reported as a UI problem when it is
        actually a malformed artifact. Failing loudly at load is much cheaper.
        """
        ids = [s.id for s in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("step ids must be unique within a capability")

        declared_inputs = {p.name for p in self.inputs}
        for step in self.steps:
            unknown = step.param_refs() - declared_inputs
            if unknown:
                raise ValueError(
                    f"step {step.id} references undeclared input(s) {sorted(unknown)}")

        declared_outputs = {o.name for o in self.outputs}
        filled = {s.extract.output for s in self.steps if s.extract}
        unknown_out = filled - declared_outputs
        if unknown_out:
            raise ValueError(f"steps extract into undeclared output(s) {sorted(unknown_out)}")
        missing = {o.name for o in self.outputs if o.required} - filled
        if missing:
            raise ValueError(
                f"required output(s) {sorted(missing)} are never extracted by any step")

        if self.resume_from and self.resume_from not in ids:
            raise ValueError(
                f"resume_from {self.resume_from!r} is not a step in this capability")

        codes = [r.code for r in self.all_outcome_rules()]
        dupes = {c for c in codes if codes.count(c) > 1}
        if dupes:
            # Two rules producing the same code is almost always a copy-paste
            # error, and it makes the caller's branching ambiguous.
            raise ValueError(f"duplicate outcome code(s) in this capability: {sorted(dupes)}")
        return self

    # -- derived views ------------------------------------------------------

    @property
    def irreversible_steps(self) -> list[Step]:
        return [s for s in self.steps if s.risk is RiskClass.IRREVERSIBLE]

    @property
    def is_read_only(self) -> bool:
        return not self.irreversible_steps

    def sensitive_inputs(self) -> set[str]:
        """Names whose values must never reach a log, an artifact or evidence."""
        return {p.name for p in self.inputs
                if p.sensitivity in (Sensitivity.PII, Sensitivity.SECRET)}

    def all_outcome_rules(self) -> list[OutcomeRule]:
        return [r for s in self.steps for r in s.outcomes] + list(self.outcomes)

    def outcome_codes(self) -> list[str]:
        """Every business outcome a caller might receive. Part of the contract:
        an agent should be able to see the failure modes before invoking."""
        return [r.code for r in self.all_outcome_rules()
                if r.classify is OutcomeClass.BUSINESS_OUTCOME]

    def tool_schema(self) -> dict[str, Any]:
        """JSON Schema for the inputs — the agent-invocable contract.

        This is why inputs are pydantic rather than a dict: a calling agent gets
        a real function signature, generated from the same definition replay
        validates against. One source of truth for 'what does this capability
        take', rather than a hand-written tool spec that drifts from the code.
        """
        props: dict[str, Any] = {}
        for p in self.inputs:
            spec: dict[str, Any] = {
                "type": {"money": "number", "date": "string"}.get(p.type, p.type),
                "description": p.description,
            }
            if p.pattern:
                spec["pattern"] = p.pattern
            if p.example is not None:
                spec["examples"] = [p.example]
            props[p.name] = spec
        return {
            "name": self.id,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": props,
                "required": [p.name for p in self.inputs if p.required],
            },
            "returns": {o.name: o.type for o in self.outputs},
            "known_outcomes": self.outcome_codes(),
            "requires_approval": not self.is_read_only,
        }

    def summary(self) -> str:
        """What a reviewer sees first."""
        risk = "READ-ONLY" if self.is_read_only else \
               f"IRREVERSIBLE ({len(self.irreversible_steps)} step(s))"
        return (
            f"{self.id} v{self.version} [{self.status.value}] — {self.name}\n"
            f"  app      {self.app.vendor} {self.app.product_version}"
            f"{' tenant=' + self.app.tenant if self.app.tenant else ' (base)'}\n"
            f"  risk     {risk}\n"
            f"  inputs   {', '.join(f'{p.name}:{p.type}' for p in self.inputs) or '(none)'}\n"
            f"  outputs  {', '.join(f'{o.name}:{o.type}' for o in self.outputs) or '(none)'}\n"
            f"  steps    {len(self.steps)}\n"
            f"  outcomes {', '.join(self.outcome_codes()) or '(none declared)'}"
        )
