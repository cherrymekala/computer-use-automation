"""Build a real capability by hand, validate it, and show what a caller sees.

This is the schema's own test bench. It does three things:

  1. Constructs `lookup_member_balance` — the exact flow tools/surface_demo.py
     walked — so we can see whether the schema can actually express a real flow
     rather than a toy one.
  2. Feeds the validators malformed artifacts, to show they fail at LOAD time
     rather than six steps into a browser session.
  3. Writes it to capabilities/lookup_member_balance.json, which is the file
     tools/replay_demo.py actually loads and executes.

The artifact this produces is HAND-WRITTEN, and its provenance says so. It exists
because replay was deliberately built before discovery: building the
consumer first is what exposes schema mistakes while they are still cheap. Two
turned up immediately and were fixed in the schema rather than worked around here
— capability-level outcomes, and reading a non-interactive grid cell by anchor.
The real discovery run replaces this file.

Run:  python -m tools.schema_demo [--write]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import ValidationError

from cua.artifact.models import (
    AppBinding,
    Capability,
    Condition,
    ConditionKind,
    Extraction,
    InputParam,
    OutcomeClass,
    OutcomeRule,
    OutputField,
    Provenance,
    Recovery,
    RecoveryAction,
    RiskClass,
    Sensitivity,
    Status,
    Step,
)
from cua.surface.types import ActionKind, Locator, Strategy, Target

FRAME = "contentFrame"


def member_id_target() -> Target:
    """The unnamed field. Chain verified against the live app by surface_demo:
    primary and label both miss, anchor resolves."""
    return Target(
        scope=FRAME,
        primary=Locator(strategy=Strategy.ROLE_NAME, role="textbox", name="Member ID"),
        fallbacks=[
            Locator(strategy=Strategy.LABEL_TEXT, name="Member ID"),
            Locator(strategy=Strategy.ANCHOR_RELATIVE, role="textbox", anchor="Member ID"),
            Locator(strategy=Strategy.CSS, css="input[name='ctl00$txtMemberId']"),
        ],
        # Verified, not assumed: tools/inspect_surface.py shows the first two miss.
        # Recording it is what lets replay tell "this is normal" from "this moved".
        recorded_index=2,
    )


def build() -> Capability:
    return Capability(
        id="lookup_member_balance",
        version="1.0.0",
        name="Look up a member's savings balance",
        description=(
            "Given a 5-digit member ID, open the member's record in Meridian Core "
            "Banking and return their savings account balance. Read-only. Returns "
            "MEMBER_NOT_FOUND if no such member exists, ACCESS_RESTRICTED if the "
            "record is flagged, and NO_SAVINGS_ACCOUNT if the member has none."
        ),
        status=Status.DRAFT,
        app=AppBinding(
            surface="web",
            vendor="meridian-core-banking",
            product_version="4.2",
            tenant=None,                       # base artifact, not tenant-specific
            entry_point="/app",
            allowed_origins=["http://127.0.0.1:8099"],
        ),
        inputs=[
            InputParam(
                name="member_id",
                type="string",
                description="The member's 5-digit identifier, e.g. 12345.",
                pattern=r"^\d{5}$",
                sensitivity=Sensitivity.PII,   # drives redaction automatically
                example="12345",
            ),
        ],
        outputs=[
            OutputField(
                name="savings_balance",
                type="money",
                description="Current balance of the member's savings account.",
                sensitivity=Sensitivity.PII,
            ),
        ],
        steps=[
            Step(
                id="open_app",
                description="Open the back-office shell",
                action=ActionKind.NAVIGATE,
                value="/app",
                risk=RiskClass.SAFE,
                checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                     text="Member Search", scope=FRAME),
            ),
            Step(
                id="enter_member_id",
                description="Type the member ID into the search field",
                action=ActionKind.TYPE,
                target=member_id_target(),
                value="${inputs.member_id}",   # validated against declared inputs
                risk=RiskClass.SAFE,
            ),
            Step(
                id="submit_search",
                description="Run the member search",
                action=ActionKind.CLICK,
                target=Target(
                    scope=FRAME,
                    primary=Locator(strategy=Strategy.ROLE_NAME, role="button",
                                    name="Search Member"),
                    fallbacks=[Locator(strategy=Strategy.CSS,
                                       css="input[name='ctl00$btnSearch']")],
                    recorded_index=0,
                ),
                risk=RiskClass.SAFE,
                # Outcomes are checked BEFORE the checkpoint, so a recognised
                # business answer is reported as an answer rather than as
                # "expected Member Detail, did not find it".
                outcomes=[
                    OutcomeRule(
                        when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                       text="No member found", scope=FRAME),
                        classify=OutcomeClass.BUSINESS_OUTCOME,
                        code="MEMBER_NOT_FOUND",
                        message="No member exists with that ID.",
                    ),
                    OutcomeRule(
                        when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                       text="must be exactly 5 digits", scope=FRAME),
                        classify=OutcomeClass.BUSINESS_OUTCOME,
                        code="INVALID_MEMBER_ID",
                        message="The member ID failed the app's own validation.",
                    ),
                    OutcomeRule(
                        when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                       text="Access Restricted", scope=FRAME),
                        classify=OutcomeClass.BUSINESS_OUTCOME,
                        code="ACCESS_RESTRICTED",
                        message="The record exists but policy forbids viewing it.",
                    ),
                ],
                checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                     text="Member Detail", scope=FRAME),
            ),
            Step(
                id="read_savings_balance",
                description="Read the balance from the Savings row of the accounts grid",
                action=ActionKind.READ,
                target=Target(
                    scope=FRAME,
                    # "The cell to the right of the cell that says Savings" — the
                    # read equivalent of anchoring a field on its label, and the
                    # only strategy that reaches a grid value whose cell has no
                    # name of its own.
                    primary=Locator(strategy=Strategy.ANCHOR_RELATIVE,
                                    role="cell", anchor="Savings", direction="right"),
                    fallbacks=[Locator(strategy=Strategy.CSS,
                                       css="table.grid tr:has(td:text-is('Savings')) td:nth-child(3)")],
                    recorded_index=0,
                ),
                risk=RiskClass.SAFE,
                extract=Extraction(output="savings_balance", transform="money"),
                outcomes=[
                    OutcomeRule(
                        when=Condition(kind=ConditionKind.TEXT_ABSENT,
                                       text="Savings", scope=FRAME),
                        classify=OutcomeClass.BUSINESS_OUTCOME,
                        code="NO_SAVINGS_ACCOUNT",
                        message="The member exists but holds no savings account.",
                    ),
                ],
            ),
        ],
        # System conditions, not business ones: none of these belong to a
        # particular step, because a session can expire or a maintenance banner
        # can appear at any point in the flow.
        outcomes=[
            OutcomeRule(
                when=Condition(kind=ConditionKind.TEXT_PRESENT,
                               text="Session Expired", scope=FRAME),
                classify=OutcomeClass.NEEDS_HUMAN,
                code="SESSION_EXPIRED",
                message="A person can sign back in and hand control back.",
            ),
            OutcomeRule(
                when=Condition(kind=ConditionKind.TEXT_PRESENT,
                               text="Server Error", scope=FRAME),
                classify=OutcomeClass.HARD_FAILURE,
                code="APP_ERROR",
                message="The application itself failed. No one can fix this in-session.",
            ),
            OutcomeRule(
                when=Condition(kind=ConditionKind.TEXT_PRESENT,
                               text="System Notice", scope=FRAME),
                classify=OutcomeClass.RECOVERABLE,
                code="MAINTENANCE_NOTICE",
                message="A dismissible interstitial is covering the page.",
                recovery=Recovery(
                    action=RecoveryAction.DISMISS,
                    target=Target(
                        scope=FRAME,
                        primary=Locator(strategy=Strategy.ROLE_NAME,
                                        role="button", name="Acknowledge"),
                        recorded_index=0,
                    ),
                    max_attempts=2,
                ),
            ),
        ],
        # Signing back in after an expiry lands a person on a fresh search form,
        # so the member id typed earlier is gone. Re-running only the failed step
        # would submit an empty form; the flow restarts from the top instead.
        resume_from="open_app",
        success=Condition(kind=ConditionKind.TEXT_PRESENT, text="Member Detail", scope=FRAME),
        provenance=Provenance(
            goal="look up member 12345 and read their current savings balance",
            model="(hand-written for schema validation; real discovery run to follow)",
            steps_explored=4,
        ),
    )


def build_open_subaccount() -> Capability:
    """The write capability. It exists so `risk: irreversible` is a demonstrated
    control rather than a field nobody exercises.

    Note the shape: five steps, four of them reads and navigation, ONE of them
    irreversible. That is the argument for classifying risk per step — a gate
    around the whole capability could only approve or refuse all five, so it gets
    configured to approve and stops being a control.
    """
    return Capability(
        id="open_savings_subaccount",
        version="1.0.0",
        name="Open a savings sub-account for a member",
        description=(
            "Open a new savings sub-account for an existing member with a given "
            "opening deposit, and return the reference number. THIS CREATES AN "
            "ACCOUNT and cannot be undone by re-running it. Requires approval."
        ),
        status=Status.DRAFT,
        app=AppBinding(
            surface="web",
            vendor="meridian-core-banking",
            product_version="4.2",
            entry_point="/app",
            allowed_origins=["http://127.0.0.1:8099"],
        ),
        inputs=[
            InputParam(name="member_id", type="string",
                       description="The member's 5-digit identifier.",
                       pattern=r"^\d{5}$", sensitivity=Sensitivity.PII, example="12345"),
            InputParam(name="opening_deposit", type="string",
                       description="Opening deposit, minimum 25.00.",
                       pattern=r"^\d+(\.\d{1,2})?$", sensitivity=Sensitivity.INTERNAL,
                       example="500.00"),
        ],
        outputs=[
            OutputField(name="account_reference", type="string",
                        description="Reference number for the newly opened account.",
                        sensitivity=Sensitivity.INTERNAL),
        ],
        steps=[
            # Deliberately navigates to the SHELL and works from there, rather
            # than jumping straight to /members/<id>/accounts/new. The direct URL
            # renders outside the iframe, so every frame-scoped locator in the
            # rest of the flow would miss — a capability has to enter the app the
            # way the app expects to be entered. (A real discovery run would find
            # this the same way we did: by trying the shortcut and watching it
            # fail.)
            Step(id="open_app", description="Open the back-office shell",
                 action=ActionKind.NAVIGATE, value="/app", risk=RiskClass.SAFE,
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Member Search", scope=FRAME)),
            Step(id="enter_member_id", description="Type the member ID",
                 action=ActionKind.TYPE, target=member_id_target(),
                 value="${inputs.member_id}", risk=RiskClass.SAFE),
            Step(id="submit_search", description="Open the member's record",
                 action=ActionKind.CLICK,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ROLE_NAME,
                                               role="button", name="Search Member"),
                               recorded_index=0),
                 risk=RiskClass.SAFE,
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Member Detail", scope=FRAME)),
            Step(id="open_form", description="Open the new sub-account form",
                 action=ActionKind.CLICK,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ROLE_NAME,
                                               role="button", name="Open Sub-Account"),
                               recorded_index=0),
                 risk=RiskClass.SAFE,
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Open Sub-Account", scope=FRAME)),
            Step(id="choose_type", description="Select the Savings account type",
                 action=ActionKind.SELECT,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ANCHOR_RELATIVE,
                                               role="combobox", anchor="Account type"),
                               recorded_index=0),
                 value="Savings", risk=RiskClass.SAFE),
            Step(id="enter_deposit", description="Type the opening deposit",
                 action=ActionKind.TYPE,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ANCHOR_RELATIVE,
                                               role="textbox", anchor="Opening deposit"),
                               recorded_index=0),
                 value="${inputs.opening_deposit}", risk=RiskClass.SAFE),
            Step(id="create_account",
                 description="Submit the form — THIS OPENS THE ACCOUNT",
                 action=ActionKind.CLICK,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ROLE_NAME,
                                               role="button", name="Create Account"),
                               recorded_index=0),
                 risk=RiskClass.IRREVERSIBLE,
                 outcomes=[
                     OutcomeRule(
                         when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                        text="must be at least", scope=FRAME),
                         classify=OutcomeClass.BUSINESS_OUTCOME,
                         code="DEPOSIT_BELOW_MINIMUM",
                         message="The opening deposit is below the product minimum."),
                 ],
                 checkpoint=Condition(kind=ConditionKind.TEXT_PRESENT,
                                      text="Sub-Account Created", scope=FRAME)),
            Step(id="read_reference", description="Read the confirmation reference",
                 action=ActionKind.READ,
                 target=Target(scope=FRAME,
                               primary=Locator(strategy=Strategy.ANCHOR_RELATIVE,
                                               role="cell", anchor="Reference"),
                               recorded_index=0),
                 risk=RiskClass.SAFE,
                 extract=Extraction(output="account_reference", transform="trim")),
        ],
        outcomes=[
            OutcomeRule(when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                       text="Session Expired", scope=FRAME),
                        classify=OutcomeClass.NEEDS_HUMAN, code="SESSION_EXPIRED",
                        message="A person can sign back in and hand control back."),
            OutcomeRule(when=Condition(kind=ConditionKind.TEXT_PRESENT,
                                       text="Server Error", scope=FRAME),
                        classify=OutcomeClass.HARD_FAILURE, code="APP_ERROR",
                        message="The application itself failed."),
        ],
        success=Condition(kind=ConditionKind.TEXT_PRESENT,
                          text="Sub-Account Created", scope=FRAME),
        provenance=Provenance(
            goal="open a savings sub-account for member 12345 with a 500.00 deposit",
            model="(hand-written; real discovery run to follow)",
            steps_explored=5,
        ),
    )


def show_validator(label: str, mutate) -> None:
    """Prove a specific validator fires, and show the message a developer sees."""
    try:
        mutate()
        print(f"  NOT CAUGHT  {label}")
    except (ValidationError, ValueError) as exc:
        msg = str(exc).splitlines()
        detail = next((l.strip() for l in msg if "Value error" in l), msg[-1].strip())
        print(f"  caught      {label}\n              {detail[:100]}")


def main() -> None:
    cap = build()

    print("=" * 78)
    print("1. WHAT A REVIEWER SEES")
    print("=" * 78)
    print(cap.summary())

    print()
    print("=" * 78)
    print("2. WHAT A CALLING AGENT SEES  (generated from the same definition)")
    print("=" * 78)
    print(json.dumps(cap.tool_schema(), indent=2))

    print()
    print("=" * 78)
    print("3. ROUND TRIP")
    print("=" * 78)
    raw = cap.model_dump_json(indent=2)
    back = Capability.model_validate_json(raw)
    print(f"  serialised to {len(raw):,} bytes of JSON")
    print(f"  round trip identical: {back.model_dump() == cap.model_dump()}")
    print(f"  read-only: {cap.is_read_only}   sensitive inputs: {sorted(cap.sensitive_inputs())}")

    print()
    print("=" * 78)
    print("4. VALIDATORS — each of these would otherwise fail mid-browser")
    print("=" * 78)

    show_validator("step references an input that was never declared",
                   lambda: cap.model_copy(update={"steps": [
                       cap.steps[0],
                       cap.steps[1].model_copy(update={"value": "${inputs.account_no}"}),
                   ]}).model_validate(cap.model_dump() | {"steps": [
                       cap.steps[0].model_dump(),
                       cap.steps[1].model_dump() | {"value": "${inputs.account_no}"},
                   ]}))

    show_validator("a required output is never extracted",
                   lambda: Capability.model_validate(
                       cap.model_dump() | {"steps": [s.model_dump() for s in cap.steps[:3]]}))

    show_validator("two steps share an id",
                   lambda: Capability.model_validate(
                       cap.model_dump() | {"steps": [
                           cap.steps[0].model_dump(),
                           cap.steps[0].model_dump(),
                           *[s.model_dump() for s in cap.steps[1:]]]}))

    show_validator("a RECOVERABLE outcome with no recovery declared",
                   lambda: OutcomeRule(
                       when=Condition(kind=ConditionKind.TEXT_PRESENT, text="x"),
                       classify=OutcomeClass.RECOVERABLE, code="X"))

    show_validator("outcome code is not SHOUTY_SNAKE_CASE",
                   lambda: OutcomeRule(
                       when=Condition(kind=ConditionKind.TEXT_PRESENT, text="x"),
                       classify=OutcomeClass.HARD_FAILURE, code="memberNotFound"))

    show_validator("a TEXT_PRESENT condition with no text",
                   lambda: Condition(kind=ConditionKind.TEXT_PRESENT))

    show_validator("a capability rule reusing a step's outcome code",
                   lambda: Capability.model_validate(cap.model_dump() | {"outcomes": [
                       *[r.model_dump() for r in cap.outcomes],
                       {"when": {"kind": "text_present", "text": "x"},
                        "classify": "hard_failure", "code": "MEMBER_NOT_FOUND"}]}))

    print()
    print("=" * 78)
    print("5. THE SAME SCHEMA, A CAPABILITY THAT WRITES")
    print("=" * 78)
    write_cap = build_open_subaccount()
    print(write_cap.summary())
    print(f"  requires_approval: {write_cap.tool_schema()['requires_approval']}")
    print(f"  irreversible step: "
          f"{[s.id for s in write_cap.irreversible_steps]} of {len(write_cap.steps)}")

    if "--write" in sys.argv:
        out = Path(__file__).resolve().parents[1] / "capabilities"
        out.mkdir(parents=True, exist_ok=True)
        for artifact in (cap, write_cap):
            path = out / f"{artifact.id}.json"
            path.write_text(artifact.model_dump_json(indent=2), encoding="utf-8")
            print(f"\nwrote capabilities/{path.name}")


if __name__ == "__main__":
    main()
