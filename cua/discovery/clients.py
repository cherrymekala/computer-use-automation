"""The real `ModelClient`: Claude via the first-party Anthropic SDK.

Chosen over a router for two capabilities that a
normalisation layer flattens, and that both bear directly on our one real failure
mode — a malformed decision:

    forced tool use   `tool_choice: {"type": "tool", "name": "act"}` removes
                      "the model replied with prose" as a failure mode, instead
                      of asking for structure politely and writing a salvage path.
                      This is also the concrete reason the model is Opus 5 and not
                      Fable 5.1, which returns a 400 for forced tool choice.
    strict: true      grammar-constrained sampling, so the arguments are
                      schema-valid by construction rather than by
                      validate-and-retry.

Plus adaptive thinking and `effort`, which are the knobs that make discovery
quality tunable rather than a matter of luck.

The Opus 5 / Sonnet 5 comparison is unaffected: they are
the same client with a different string, so running both and publishing the
difference stays a config change.

Deliberately not imported by `cua.discovery` at package level — the dependency is
optional, and `ReplayedModel` means the loop is fully tested without it.
"""
from __future__ import annotations

from typing import Any

from ..artifact.models import RiskClass
from .model import Decision, ModelRefusal, Turn, Verb
from .prompt import ACT_TOOL, SYSTEM, render_turn

#: . Sonnet 5 is the configured comparison, not a fallback.
DEFAULT_MODEL = "claude-opus-5"
COMPARISON_MODEL = "claude-sonnet-5"


def decision_from_args(args: dict[str, Any]) -> Decision:
    """Turn validated tool arguments into a `Decision`.

    Separate from the client so the same mapping is used by anything that reads
    a recorded tool call back — and so a decision means one thing regardless of
    where it came from.
    """
    try:
        verb = Verb(args["verb"])
    except (KeyError, ValueError) as exc:
        raise ModelRefusal(f"unusable verb in tool call: {args!r}") from exc
    return Decision(
        verb=verb,
        ref=args.get("ref") or None,
        value=args.get("value"),
        risk=RiskClass(args["risk"]) if args.get("risk") else RiskClass.SAFE,
        expect_text=args.get("expect_text") or None,
        output_name=args.get("output_name") or None,
        reasoning=args.get("reasoning", ""),
        done_reason=args.get("done_reason", ""),
        raw=args,
    )


class AnthropicClient:
    """Claude, forced to answer with one well-formed action."""

    def __init__(self, model: str = DEFAULT_MODEL, *, effort: str = "high",
                 api_key: str | None = None, spec_note: str = "") -> None:
        try:
            from anthropic import Anthropic
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise ImportError(
                "the anthropic SDK is not installed — `pip install anthropic`, or "
                "use ReplayedModel to run a recorded transcript") from exc
        self._client = Anthropic(api_key=api_key) if api_key else Anthropic()
        self.model = model
        self.effort = effort
        self.spec_note = spec_note
        #: Recorded in artifact provenance. A reviewer approving an automation is
        #: entitled to know which model wrote it, and at what effort.
        self.surface_of_origin = f"anthropic/{model} (effort={effort})"
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def decide(self, turn: Turn) -> Decision:
        response = self._client.messages.create(
            model=self.model,
            max_tokens=2048,
            system=SYSTEM,
            # Discovery is multi-step reasoning over an unfamiliar screen, which
            # is exactly what adaptive thinking is for. `effort` is the knob that
            # trades depth against spend.
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            tool_choice={"type": "tool", "name": "act"},
            tools=[{**ACT_TOOL, "strict": True}],
            messages=[{"role": "user", "content": render_turn(turn, self.spec_note)}],
        )

        self.calls += 1
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.input_tokens += getattr(usage, "input_tokens", 0) or 0
            self.output_tokens += getattr(usage, "output_tokens", 0) or 0

        # A refusal arrives as a 200 with stop_reason "refusal", so check it
        # before reading content — and treat it as the loop's stuck condition
        # rather than a crash, because that is what it is.
        if getattr(response, "stop_reason", None) == "refusal":
            raise ModelRefusal(
                f"the model declined this turn: "
                f"{getattr(response, 'stop_details', None)}")

        for block in response.content:
            if getattr(block, "type", None) == "tool_use":
                # Parse, never string-match: escaping inside tool inputs varies.
                return decision_from_args(dict(block.input))

        raise ModelRefusal(f"no tool call in the response (stop_reason="
                           f"{getattr(response, 'stop_reason', '?')})")

    def classify(self, prompt: str, tool: dict[str, Any], turn: Turn) -> dict[str, Any]:
        """One-shot typed question. Same forced-tool guarantee as `decide`.

        Lower effort than discovery on purpose: this is a single judgement about
        one screen, not multi-step planning, and paying `high` for it would be
        paying for reasoning the task does not need.
        """
        response = self._client.messages.create(
            model=self.model,
            max_tokens=1024,
            system=prompt,
            thinking={"type": "adaptive"},
            output_config={"effort": "medium"},
            tool_choice={"type": "tool", "name": tool["name"]},
            tools=[{**tool, "strict": True}],
            messages=[{"role": "user", "content":
                       f"<observation untrusted=\"true\">\n{turn.observation}\n"
                       f"</observation>"}],
        )
        self.calls += 1
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.input_tokens += getattr(usage, "input_tokens", 0) or 0
            self.output_tokens += getattr(usage, "output_tokens", 0) or 0
        for block in response.content:
            if getattr(block, "type", None) == "tool_use":
                return dict(block.input)
        raise ModelRefusal("no classification returned")

    def cost_note(self) -> str:
        """Measured usage. The REPORT quotes a real figure rather than an
        estimate, and this is where that figure comes from."""
        return (f"{self.calls} calls, {self.input_tokens:,} input tokens, "
                f"{self.output_tokens:,} output tokens")
