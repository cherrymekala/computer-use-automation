# Computer-Use Automation System

An LLM works out how to do something in an app it has never seen. That gets
recorded as a typed, versioned artifact. From then on the artifact replays with
no model anywhere in the decision loop.

The app it drives is a mock legacy bank back-office that I wrote to be
unpleasant: nested layout tables, `<font>` tags, an iframe, no test IDs and
element IDs that change on every render.

```
   goal in English
         |
         v
   discovery loop          the model runs here, once
         |                 it points at "textbox#0"; code builds the locator
         v
   capability.json         typed, versioned, DRAFT until a human approves it
         |
         v
   replay engine           no model, enforced by a test
                           business outcome / recoverable / needs human / failure
```

## Getting it running

Nothing here needs an API key except the two discovery demos at the bottom.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

.venv/bin/python -m pytest tests -q       # 113 tests, about a fifth of a second
.venv/bin/python -m tools.replay_demo     # start here
```

Each demo boots the mock app, drives a real browser, and exits non-zero if the
thing it claims stops being true.

| Command | What you see |
|---|---|
| `tools.replay_demo` | One artifact, eight scenarios, five different statuses. The best single view of the system |
| `tools.inspect_surface` | Proof the target app is as awkward as I say: IDs change per render, the Member ID input has no accessible name |
| `tools.surface_demo` | The locator chain resolving live, reporting which strategy won each time |
| `tools.schema_demo` | The artifact schema, the tool schema a calling agent sees, and seven validators rejecting bad artifacts |
| `tools.safety_demo` | Same artifact, six policies, six answers. An account gets opened under exactly one of them |
| `tools.discovery_demo` | Discovery against the real app, then replaying whatever it found |
| `tools.escalation_demo` | A separate CDP client takes over the live browser session and the automation carries on |

Pass `--evidence` to any of them to regenerate `evidence/`.

## The two that need a key

```bash
echo 'ANTHROPIC_API_KEY=sk-ant-...' > .env     # gitignored
.venv/bin/python -m tools.discovery_demo --real --evidence
.venv/bin/python -m tools.probe_demo    --real --evidence
```

About 13 cents for both. Without `--real`, `discovery_demo` runs a hand-written
transcript instead, which is labelled as a fixture everywhere it shows up
including in the artifact's own provenance. I was careful about that because a reviewer
who catches a fabricated "model run" has learned everything they need about a
submission.

## Where to look

[REPORT.md](REPORT.md) is the write-up: architecture, schema, error handling,
escalation, safety and what I cut.

If you only open two source files, make them `cua/artifact/models.py` (the
schema, which is the centre of the design) and `cua/replay/engine.py` (whose
docstring lists the step ordering, which is most of the argument). The reasoning
behind each decision, including alternatives I rejected, lives in the module
docstrings rather than in a separate design document.

## Layout

```
cua/
  surface/     perceive and act. The only place that knows a browser exists
  artifact/    the capability schema
  replay/      deterministic execution, with no route to a model
  safety/      allowlist, risk gate, approvals, redaction
  discovery/   the only place a model runs
  escalation/  control transfer over CDP
target/        the mock app (fabricated data, no real PII)
tools/         eight runnable demos
tests/         113 tests
evidence/      output from real runs only
```

Roughly 5,100 lines of library, 2,300 of tests, 1,700 of demos.

## One thing to check first

`tests/test_replay_has_no_model.py` enforces that no model is reachable from the
replay engine. It walks the import graph statically, then imports the engine in a
clean subprocess and inspects `sys.modules`. If you can make that test fail, the
central claim of this system is false and everything else is decoration.
