"""Redaction derived from the schema, not remembered at each log site.

Computed once per run from the capability's declaration, so no one has to
remember to mask at every print, log line and evidence file. That kind of
discipline fails the first time somebody adds a log statement in a hurry, and it
fails silently, in a file that gets committed.

It masks input values anywhere they appear in text, error messages included,
which is where they most often leak. It masks an output whose value we never knew
in advance, because the declaration says the field is sensitive even when the
content does not.

It cannot classify what was never declared; `with_observed` below is a partial
answer. And it cannot touch a screenshot, which is why evidence capture is
policy-gated rather than automatic.
"""
from __future__ import annotations

from typing import Any

from ..artifact.models import Capability, Sensitivity

#: Values at or above these levels never appear in a log, a trace or an artifact.
REDACTED_LEVELS = (Sensitivity.PII, Sensitivity.SECRET)


class Redactor:
    """Masks sensitive values for one run of one capability."""

    def __init__(self, swaps: list[tuple[str, str]], masked_outputs: set[str]) -> None:
        self._swaps = swaps
        self._masked_outputs = masked_outputs

    @classmethod
    def for_run(cls, cap: Capability, inputs: dict[str, Any]) -> Redactor:
        swaps = [(str(inputs[name]), f"<{name}>")
                 for name in sorted(cap.sensitive_inputs())
                 if inputs.get(name) not in (None, "")]
        # Longest first: masking "1234" before "12345" would leave a stray digit
        # behind and produce "<member_id>5", which is worse than not masking at
        # all because it looks redacted.
        swaps.sort(key=lambda pair: len(pair[0]), reverse=True)
        masked = {o.name for o in cap.outputs if o.sensitivity in REDACTED_LEVELS}
        return cls(swaps, masked)

    def with_observed(self, values) -> "Redactor":
        """A redactor that ALSO masks values the model could only have read off
        the screen.

        This exists because of a real model run. Asked to summarise what it had
        done, Claude wrote "Looked up member <member_id> (Dana Whitfield)". The
        member id was masked — it was a declared input. The NAME was not, because
        nothing declared it: the model read it off the page and repeated it.

        So there is a second channel. Declared inputs are one path for sensitive
        data to reach a log; **model free text is another**, and no declaration
        covers it. The mitigation is the only principled one available: anything
        the application showed us is the application's data, so if the model
        repeats one of those values back, mask it too.

        This over-masks — "Savings" and "Active" are values on that screen as
        surely as the name is — and a committed transcript that reads
        "<redacted> account balance" is the right trade for one that reads
        "Dana Whitfield". It is applied to FREE TEXT only, never to the
        structured decision line, which would otherwise lose its meaning.
        """
        extra = [(v, "<redacted>") for v in {str(x) for x in values}
                 if len(str(v)) >= 4]
        merged = [*self._swaps, *extra]
        merged.sort(key=lambda pair: len(pair[0]), reverse=True)
        return Redactor(merged, set(self._masked_outputs))

    def text(self, value: str | None) -> str | None:
        if not value:
            return value
        for raw, mask in self._swaps:
            value = value.replace(raw, mask)
        return value

    def output(self, name: str, value: Any) -> Any:
        """Mask a value we are only able to classify by its declaration.

        Returned to the caller unmasked — they asked for it — but masked in the
        trace, which is the thing that gets committed and shared.
        """
        if name in self._masked_outputs:
            return f"<{name}>"
        return self.text(str(value))

    def summarise_inputs(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """A safe rendering of a call, for approval prompts and audit records.

        An approver needs enough to make a decision. "Open an account for
        <member_id>" is not enough; "for member 12345 with a 500.00 deposit" is.
        So non-sensitive values are shown in full and sensitive ones are masked,
        which is exactly the split the schema already declares.
        """
        return {name: self.text(str(value)) for name, value in inputs.items()}
