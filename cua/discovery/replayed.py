"""A `ModelClient` that answers from a recorded transcript instead of a model.

Two jobs, and the second is the one that matters:

1.  **Testing without a key.** Every branch of the discovery loop — a bad ref, an
    unrecordable control, a rejected checkpoint, a stuck repeat, an irreversible
    action — can be exercised deterministically and for free. Those branches are
    exactly the ones a real model rarely takes, so they are exactly the ones that
    would otherwise never be tested.

2.  **Re-running a real discovery in CI.** Once a live run has happened, its
    decisions are saved and can be replayed against the app forever, with no key
    and no spend. That is a genuinely useful thing to have: it turns "the
    discovery loop works" from a claim into something CI re-checks.

**Honesty rule: a transcript is never evidence of a model run.**
A hand-written transcript is a test fixture and says so in `origin`; only a file
produced by an actual model run may claim to be one. `is_recorded_from_model`
carries that distinction, and nothing written by hand is ever committed to
`/evidence/`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..artifact.models import RiskClass
from .model import Decision, ModelRefusal, Turn, Verb


@dataclass
class Transcript:
    decisions: list[Decision]
    origin: str
    """Where these came from, in plain words. Either a real model and run id, or
    'hand-written fixture'. This string ends up in artifact provenance, so it has
    to be true."""

    is_recorded_from_model: bool = False

    @classmethod
    def from_file(cls, path: str | Path) -> Transcript:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            decisions=[_decision_from(d) for d in raw["decisions"]],
            origin=raw.get("origin", "unknown"),
            is_recorded_from_model=bool(raw.get("is_recorded_from_model", False)),
        )

    def to_file(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps({
            "origin": self.origin,
            "is_recorded_from_model": self.is_recorded_from_model,
            "decisions": [_decision_to(d) for d in self.decisions],
        }, indent=2), encoding="utf-8")


class ReplayedModel:
    """Satisfies `ModelClient` from a fixed list of decisions."""

    def __init__(self, transcript: Transcript) -> None:
        self.transcript = transcript
        self.index = 0
        self.turns: list[Turn] = []
        self.surface_of_origin = (
            f"replayed:{transcript.origin}" if transcript.is_recorded_from_model
            else f"fixture:{transcript.origin}")

    def decide(self, turn: Turn) -> Decision:
        self.turns.append(turn)
        if self.index >= len(self.transcript.decisions):
            # Running past the end means the loop asked for more turns than the
            # transcript anticipated — a refusal rather than an exception, because
            # that is exactly how a real model failing to converge should be
            # handled, and the loop already knows what to do with it.
            raise ModelRefusal(
                f"transcript {self.transcript.origin!r} has only "
                f"{len(self.transcript.decisions)} decisions")
        decision = self.transcript.decisions[self.index]
        self.index += 1
        return decision


def _decision_from(raw: dict[str, Any]) -> Decision:
    return Decision(
        verb=Verb(raw["verb"]),
        ref=raw.get("ref"),
        value=raw.get("value"),
        risk=RiskClass(raw.get("risk", "safe")),
        expect_text=raw.get("expect_text"),
        output_name=raw.get("output_name"),
        reasoning=raw.get("reasoning", ""),
        done_reason=raw.get("done_reason", ""),
    )


def _decision_to(d: Decision) -> dict[str, Any]:
    out: dict[str, Any] = {"verb": d.verb.value, "reasoning": d.reasoning}
    for key, value in (("ref", d.ref), ("value", d.value),
                       ("expect_text", d.expect_text), ("output_name", d.output_name),
                       ("done_reason", d.done_reason)):
        if value:
            out[key] = value
    if d.risk is not RiskClass.SAFE:
        out["risk"] = d.risk.value
    return out


class RecordingModel:
    """Wraps a real `ModelClient` and captures its decisions as a `Transcript`.

    So a real discovery run happens once, and can then be re-run against the app
    forever — in CI, on a reviewer's laptop — with no key and no spend. That turns
    "the discovery loop works" from a claim into something re-checkable.

    The saved transcript is marked `is_recorded_from_model=True`, which is the
    flag that separates a real run from a hand-written fixture everywhere it
    matters, including artifact provenance.
    """

    def __init__(self, inner, origin: str | None = None) -> None:
        self._inner = inner
        self.decisions: list[Decision] = []
        self.origin = origin or getattr(inner, "surface_of_origin", "unknown model")
        self.surface_of_origin = getattr(inner, "surface_of_origin", self.origin)

    def decide(self, turn: Turn) -> Decision:
        decision = self._inner.decide(turn)
        self.decisions.append(decision)
        return decision

    def transcript(self) -> Transcript:
        return Transcript(decisions=list(self.decisions), origin=self.origin,
                          is_recorded_from_model=True)
