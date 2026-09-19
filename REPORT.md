# Report

Every number here came out of a run that happened. Member IDs and names are
fabricated fixture data from the mock app in `target/`.

## 1. Architecture

A goal in English goes to an LLM loop that drives a live app. The successful run
becomes a typed artifact. From then on the artifact replays with no model in the
decision loop.

Three protocols, one implementation each: `Surface` (observe, act, resolve,
identify), `ModelClient` (decide), and `Approver`/`Operator`. The evidence they
aren't decorative is that the replay engine is tested almost entirely against a
scripted surface with no browser. If it could only be tested by mocking
Playwright, the seam wouldn't exist.

The division I'd most want to defend:

```
the model decides   which control, which verb, what to type, when it's done
the code decides    how that control is identified, whether the locator survives,
                    whether the checkpoint is true, whether the action is allowed
```

So a worse model gives you a shorter or failed discovery, never a worse artifact.
The model only ever says `textbox#0`; it has no way to write a locator. Ask one
for a selector and you get `#ctl00_txtMemberId_8895e9`, which is correct at that
instant and broken on the next render.

The real run cost $0.080 (Claude Opus 5, five turns, 35 seconds). Every replay
after that is 1.7 seconds and free. That ratio is the economic argument.

I built replay before discovery deliberately, so the consumer would expose schema
mistakes while they were cheap. It caught four, two of them schema changes that
would have invalidated recorded artifacts if found later.

## 2. Artifact schema

An artifact is a capability contract, not a recorded macro. Two audiences shaped
it: an agent deciding whether to invoke it without reading a step and a human
approving it from a diff.

```jsonc
{ "id": "lookup_member_balance", "version": "1.0.0", "status": "draft",
  "app":     { "vendor": "meridian-core-banking", "product_version": "4.2",
               "tenant": null, "allowed_origins": ["..."] },
  "inputs":  [ { "name": "member_id", "pattern": "^\\d{5}$", "sensitivity": "pii" } ],
  "outputs": [ { "name": "savings_balance", "type": "money" } ],
  "steps":   [ { "id": "...", "action": "type", "risk": "safe",
                 "target": { "primary": {...}, "fallbacks": [...], "recorded_index": 2 },
                 "value": "${inputs.member_id}", "checkpoint": {...}, "outcomes": [...] } ],
  "outcomes":    [ /* conditions that can happen at any step */ ],
  "resume_from": "open_app",
  "success":     { "kind": "text_present", "text": "Member Detail" },
  "provenance":  { "goal": "...", "model": "anthropic/claude-opus-5", "run_id": "..." } }
```

Outcomes are data, not code. Teaching the system that "No member found" means
`MEMBER_NOT_FOUND` is an artifact edit you review in a pull request. The engine
knows how to classify and has no idea what it means.

Risk is per step. The write capability here is eight steps, seven of them safe. A
gate around the whole thing could only approve or refuse all eight, so it would
get set to approve and stop being a control.

Sensitivity is declared on inputs, so redaction falls out of the schema instead of
being remembered at each log site.

`recorded_index` needs the locator chain explained first. Every target carries an
ordered list of ways to find its control, and replay walks that list and uses the
first entry matching exactly one thing. For the Member ID input the list is:

```
0  role=textbox, name="Member ID"        no match: the input has no accessible name
1  the control labelled "Member ID"      no match: there is no <label for>
2  textbox to the right of "Member ID"   MATCHES
3  css [name='ctl00$txtMemberId']        (last resort, never reached)
```

`recorded_index: 2` stores which entry won when the flow was recorded. The obvious
alternative is to flag "we fell past the first choice" as drift, and that is
useless here: entries 0 and 1 never match this field, so position 2 wins on every
single run and the alarm would sound forever.

Comparing against what was recorded is what makes it a signal instead of noise. If
a later run resolves at 3, the anchor text changed and the app has moved
underneath the artifact. That is worth knowing on the day it happens rather than
on the day the chain runs out of fallbacks entirely.

`Capability.tool_schema()` generates the JSON Schema a calling agent sees,
including `known_outcomes` and a `requires_approval` flag derived from whether any
step is irreversible. Eighteen validators run at load, six of them
whole-capability coherence checks, so a malformed artifact fails immediately
rather than four seconds into a browser session.

## 3. Determinism & error handling

The taxonomy is borrowed from RPA rather than invented, split three ways because
"recoverable" deserves its own class:

| Class | Meaning | Retry? |
|---|---|---|
| `business_outcome` | A legitimate answer the caller needs | Never |
| `recoverable` | A known nuisance the automation clears itself | Bounded, recovery declared |
| `needs_human` | A person could fix this in the live session | Goes to escalation |
| `hard_failure` | Nobody can fix it in-session | Stop, keep evidence |

Per step, in order: substitute parameters, act, re-observe once (cached, so
everything below judges the same moment), check the origin allowlist, match
outcome rules, recover if recoverable, treat an unexplained failure as
unclassified, assert the checkpoint, extract outputs.

Outcome rules before the checkpoint is the line that matters. Reverse them and
looking up a member who doesn't exist gets reported as "expected 'Member Detail',
did not find it", which is indistinguishable from the app being down. From
`evidence/replay/record-not-found.json`:

```
RECORD NOT FOUND -> BUSINESS_OUTCOME   MEMBER_NOT_FOUND
  error: None   failed_step: None   checkpoint_ok: None   (never even asked)
```

The result contract has six statuses so a caller has something to branch on:
success with outputs, a business outcome, needs-human, failure, rejected (the call
was malformed), blocked (policy said no). No exceptions anywhere.

The locator chain is fixed data, not model-based self-healing, which would put a
model back in the decision loop. Ambiguity counts as failure rather than a coin
toss. Every fallback was probed at record time with two questions: does this match
exactly one control and is that the control we meant. The second matters more
than it looks, because a candidate can resolve uniquely to the wrong control and
give you an artifact that replays cleanly into the wrong box.

What the real run found: Claude picked the member ID as proof the search had
worked. That's a good checkpoint, since it verifies you opened the right record,
and it baked `12345` into the artifact, which would have failed silently for every
other member. Parameter references now work anywhere a value can appear, so the
strong check survives and generalises. A hand-written fixture could never have
produced that bug, which is the best argument I have for insisting the discovery
run be real.

A happy-path recording also contains no error handling, since nothing went wrong.
So `tools.probe_demo` replays the flow deliberately broken, once per scenario and
asks the model what kind of situation each screen is. Starting from an artifact
with zero outcome rules it proposed four correct ones (`MEMBER_NOT_FOUND`,
`MEMBER_ACCESS_RESTRICTED`, `SESSION_EXPIRED`, `MEMBER_GATEWAY_UNAVAILABLE`), each
firing on exactly the right scenario. Half the scenarios are data-driven and need
no hook into the app at all.

Classifying was the easy half. Choosing the text each rule keys on went wrong
three times: the longest distinguishing text on the not-found screen contains the
input, so the rule only fired for member 99999 and on the no-savings screen it
was the member's name, which describes one customer rather than a situation. What
finally worked isn't a heuristic. A marker is only accepted if it tells its own
scenario apart from every other scenario in the same probe. Everything the probe
produces is a proposal on a DRAFT artifact for a human to approve.

## 4. Heterogeneity & multi-tenant

`cua/surface/types.py` isn't allowed to mention the DOM, HTML, CSS or a browser,
with one labelled exception for a last-resort CSS locator. Everything is `role`,
`name`, `value` and `scope`, because those exist everywhere:

| | role | name |
|---|---|---|
| Web | ARIA role | accessible name |
| Windows | `ControlType` | `Name` (UI Automation) |
| macOS | `AXRole` | `AXTitle` |
| Linux | `AtspiRole` | accessible name |

A desktop surface is one class, not a new schema plus a new engine plus a new
taxonomy. Anchor-relative targeting generalises the same way: "the field to the
right of the label that says Member ID" is how you find things in an AX tree. I
checked rather than assumed and role-plus-name returns zero matches for that
input, so the anchor is the only strategy that reaches it.

Multi-tenant I did not build. The artifact keys on vendor plus product version
with `tenant` null on a base artifact and the plan was base plus override merged
at load. The field is there and nothing reads it. Calling that multi-tenant
support would be the wrong kind of claim. What does exist: anchor matching is
deliberately lenient, so `Member ID`, `Member ID:` and `Member Id` all match and
one artifact already survives cosmetic differences between tenants.

## 5. Escalation & handoff

The claim is deliberately falsifiable. A person operates the same live session
(same cookies, same tab, same page state) and the automation carries on from where
it paused.

The browser runs with a remote debugging port. The automation drives it over one
Playwright connection and the human attaches over CDP with their own, separate
connection. That separation is the only reason this is testable at all: a
`simulate_human_fix()` on our own surface would prove nothing. From
`evidence/escalation/session-handoff.json`:

```
before   tab=80097968A2F7277ACD3E619CB79B7A84   cookies=[]
operator tab=80097968A2F7277ACD3E619CB79B7A84
after    tab=80097968A2F7277ACD3E619CB79B7A84   cookies=[session]
```

A relaunched browser shows a different target id and an empty jar, and a test
deliberately produces the `DIFFERENT TAB` verdict so the check can fail.

Coming back isn't the same as never leaving. Resume re-checks the origin allowlist
first, then checks whether the step's checkpoint already holds. If the person did
the job themselves, re-running would do it twice and on the open-an-account step
twice means two accounts. Only then does it re-run.

My first live handoff failed, for a better reason than the fix. Signing back in
after an expiry drops the person on a fresh search form, so the member ID typed
two steps earlier is gone and re-running only the failed step submitted an empty
form. The automation can't know how far a fix reset things, so `resume_from`
declares where a resumed run restarts, bounded at one rewind. `NoOperator` is the
default, so nobody being available is an ordinary outcome rather than a hang.

## 6. Safety

Reach is bounded and the narrower of two allowlists wins. The deployment says what
may be touched, the capability says what it needs and a capability can restrict
itself but never widen. Checked at admission and again after every step, because
apps redirect.

The risk gate is per step and runs mid-flow. From `tools.safety_demo`, six steps
ran and the seventh stopped:

```
GATE  create_account   click   -   0ms
  gate deny approval@create_account by deny-all: no approver configured
  accounts on file for the member: 2 -> 2   (nothing was created)
```

That count is read back from the app over HTTP, because reading it off our own
result object would be circular. The mock genuinely opens accounts, so "nothing
was created" is falsifiable.

An approval names `capability@version#step`. Approve a capability once and let it
run forever and the day someone re-records it the standing approval covers a flow
nobody reviewed. Everything fails closed: no default allowlist, an empty list
denies everything, an engine with no guard denies everything.

Where it stops. Model free text is a second channel that declaration can't cover.
Asked to summarise, the model wrote "Looked up member `<member_id>` (Dana
Whitfield)". The ID was masked because it was declared; the name wasn't, because
nothing declared it. I now mask every value the screen showed when it appears in
free text, which over-masks and still misses paraphrase. Declared-sensitive values
are guaranteed, free text gets best effort and those are different promises.
Screenshots can't be redacted at all, so capture is opt-in and skipped on policy
blocks where it diagnoses nothing anyway.

On injection: observations are text the app controls. The action vocabulary is
closed, so the worst an injection does is pick a bad action from six verbs, and
the risk gate is code-side so the irreversible one still stops. Relatedly, the
model may raise a risk classification but never lower it.

## 7. Cuts

**Multi-tenant override merge.** Designed, declared, not implemented. The surface
seam and error taxonomy are weighted higher and a half-built override is worse
than an honest gap.

**Desktop surface.** Protocol only. The argument that it's one class is
structural, but it's an argument rather than a running UIA implementation.

**Operator console.** A CLI and a scripted CDP client, not a web UI. The
interesting part lives in the control-transfer protocol, not in buttons.

**Absence-defined outcome rules.** `NO_SAVINGS_ACCOUNT` can't be discovered from
one example, because "has no savings account" and "is Marcus Ilenko's page" are
both true of that screen. The probe reports that instead of guessing.

**Production feedback.** An unclassified replay failure is a natural candidate
outcome rule: capture, propose, queue for review. Designed, not built.

**Unit tests for LLM behaviour.** Tests cover the deterministic half. The model is
exercised by real runs whose output is committed.

Next, in order: the absence-condition probe using two records per scenario, since
it closes the only error-discovery gap I know how to close; the tenant override
merge; then a second `Surface` against Windows UIA, which is the only honest way
to find out whether the seam is as clean as this says.
