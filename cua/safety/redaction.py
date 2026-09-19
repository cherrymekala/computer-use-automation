"""Redaction, derived from the schema rather than remembered at each log site.

This is the whole argument for declaring `sensitivity` on inputs and outputs. The
alternative — remembering to mask at every print, log line, trace record and
evidence file — fails the first time someone adds a log statement in a hurry, and
it fails silently, and it fails in a file that gets committed.

Here it is computed once per run from the capability's own declaration, and every
layer above asks this object instead of deciding for itself.

What this can and cannot do, stated honestly because it matters:

  CAN   mask input values anywhere they appear in text — error messages included,
        which is where they most often leak (`could not type '881234' into ...`).
  CAN   mask an output whose VALUE we never knew in advance, because the
        declaration tells us the field is sensitive even when the content does not.
  CANNOT classify what was never declared — see `with_observed` below for the
        partial mitigation, and the REPORT for the honest limit.
  CANNOT mask a screenshot. A PNG of a page showing a member's name is sensitive
        data and no amount of string replacement helps. That is a real limitation
        and the reason evidence capture is policy-gated rather than automatic.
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
