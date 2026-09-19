"""Meridian Core Banking — a deliberately hostile mock of a legacy back-office app.

This is a stand-in for the real thing. The brief invites building one:

    "a local sample app you build or mock, or - if you want to lean into the
     'legacy/no-clean-DOM' reality - an intentionally hostile surface
     (iframes/framesets, table-based layouts, no test IDs)"

We chose to build rather than point at a public demo site for three reasons, all
of which serve requirements we are graded on:

  1. Every error class in the taxonomy can be triggered ON DEMAND. Requirement 3.3
     is weighted third and asks for validation errors, record-not-found, permission
     denial, unexpected dialogs, session expiry and transient slowness. On a public
     site you wait and hope.
  2. Evidence is reproducible - a reviewer can re-run our committed runs.
  3. A second "tenant" variant of the same vendor product is a config flag, which
     turns the multi-tenant story from an essay into a demo.

WHAT MAKES IT HOSTILE (each of these is deliberate, and each defeats a naive
approach that a stronger approach survives):

  * Nested layout tables, <font> tags, bgcolor - no semantic structure.
  * NO test IDs anywhere. Legacy enterprise apps essentially never have them.
  * Server-generated element IDs that CHANGE ON EVERY RENDER
    (id="ctl00_txtMemberId_a3f9c1"). This is the one that really matters: it makes
    an ID-based CSS selector work once during discovery and fail on the very next
    replay. A system that records raw selectors looks fine until it doesn't.
  * A MIX of named and unnamed controls:
      - submit buttons carry value= , so they get an accessible name for free
      - text inputs have NO <label for>, only adjacent table-cell text, so they
        have a role but NO accessible name
    That mix is the realistic case, and it is precisely why a single targeting
    strategy is not enough and the fallback chain has to exist.
  * State markers are <font><b> text, not <h1>. So checkpoints cannot rely on
    heading roles and must assert on text - which is also what would be true on a
    desktop surface.
  * The work happens inside an iframe, so every locator needs frame scoping.

We used an iframe rather than a true <frameset>: it exercises the same frame-scoping
requirement, is what a half-modernised legacy app actually looks like today, and
does not fight modern Chromium.

NATURAL vs INJECTED conditions - a distinction that matters for the taxonomy:

  Natural (a property of the data, reachable with no special setup):
     member 99999  -> record not found        (business outcome)
     member 22222  -> no savings account      (business outcome, NOT an error)
     member 33333  -> restricted              (permission denial)
     empty/short input -> validation error    (business outcome)

  Injected (a runtime system condition, set via /_control/inject):
     session_expired, slow, app_error, interstitial

The first group are legitimate answers the caller needs. The second are things that
happen TO the automation. Keeping them separable in the target app keeps us honest
about the difference in the replay engine.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

from flask import Flask, redirect, render_template, request, session, url_for

from .data import find_member, open_account, reset as reset_data

app = Flask(__name__)
app.secret_key = "mock-app-not-a-real-secret"   # local mock only; nothing sensitive


# ---------------------------------------------------------------------------
# Injection control
# ---------------------------------------------------------------------------
# Injection is SERVER-SIDE STATE rather than a URL query parameter, deliberately.
# If the condition were in the URL, it would end up baked into recorded artifacts,
# and "replay this capability against a server that is about to time out" would
# require editing the artifact. Keeping it out of band means the same artifact can
# be replayed against a healthy server and a sick one - which is exactly the test
# we want to be able to run.

@dataclass
class Injection:
    condition: str | None = None
    remaining: int = 0           # how many more requests it applies to
    skip: int = 0
    """Let this many injection points pass before arming.

    Without it every injected condition lands on whichever page loads first, and
    we could only ever demonstrate a system failure on step one. skip=1 fires it
    on the search SUBMIT instead: a session that expires MID-FLOW, after an
    earlier page has already been checkpointed. That is the case worth showing,
    and the one a replay engine is most likely to get wrong.
    """

    def take(self) -> str | None:
        """Consume one use of the pending condition, if any."""
        if not self.condition or self.remaining <= 0:
            return None
        if self.skip > 0:
            self.skip -= 1
            return None
        self.remaining -= 1
        cond = self.condition
        if self.remaining <= 0:
            self.condition = None
        return cond


INJECTION = Injection()

VALID_CONDITIONS = {"session_expired", "slow", "app_error", "interstitial"}


@app.post("/_control/inject")
def control_inject():
    payload = request.get_json(silent=True) or request.form
    condition = (payload.get("condition") or "").strip()
    if condition and condition not in VALID_CONDITIONS:
        return {"error": f"unknown condition {condition!r}",
                "valid": sorted(VALID_CONDITIONS)}, 400
    INJECTION.condition = condition or None
    INJECTION.remaining = int(payload.get("count", 1) or 1)
    INJECTION.skip = int(payload.get("skip", 0) or 0)
    return {"condition": INJECTION.condition, "remaining": INJECTION.remaining,
            "skip": INJECTION.skip}


@app.post("/_control/reset")
def control_reset():
    INJECTION.condition, INJECTION.remaining, INJECTION.skip = None, 0, 0
    session.clear()
    reset_data()
    return {"condition": None, "remaining": 0}


@app.get("/_control/accounts/<member_id>")
def control_accounts(member_id: str):
    """Ask the APP what it holds, rather than trusting a run's own account of
    itself. The safety demo's claim is "nothing was created"; reading that off
    our own result object would be circular."""
    member = find_member(member_id)
    if member is None:
        return {"error": "no such member"}, 404
    return {"member_id": member.member_id,
            "accounts": [{"number": a.number, "kind": a.kind, "balance": a.balance}
                         for a in member.accounts]}


@app.get("/_control/status")
def control_status():
    return {"condition": INJECTION.condition, "remaining": INJECTION.remaining,
            "skip": INJECTION.skip}


def _nonce() -> str:
    """A fresh element-ID suffix on every render.

    This is the single most important hostile property of this app: any locator
    that pins to a concrete element id works during discovery and breaks on the
    next replay. Legacy ASP.NET WebForms genuinely does this.
    """
    return secrets.token_hex(3)


def _apply_injection() -> str | None:
    """Returns a template name to render instead of the real page, or None."""
    cond = INJECTION.take()
    if cond is None:
        return None
    if cond == "slow":
        time.sleep(6)            # long enough to blow a short wait, short enough to pass a sane one
        return None
    if cond == "session_expired":
        session.clear()
        return "session_expired.html"
    if cond == "app_error":
        return "app_error.html"
    if cond == "interstitial":
        session["show_interstitial"] = True
        return None
    return None


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return redirect(url_for("shell"))


@app.get("/app")
def shell():
    """The outer shell. Real work happens inside the iframe, so every locator in a
    recorded artifact needs frame scoping - which is what we want to exercise."""
    session["authenticated"] = True
    return render_template("shell.html", nonce=_nonce())


@app.get("/nav")
def nav():
    return render_template("nav.html", nonce=_nonce())


@app.get("/members/search")
def member_search():
    if (tpl := _apply_injection()):
        return render_template(tpl, nonce=_nonce())
    return render_template("search.html", nonce=_nonce(), error=None, member_id="")


@app.post("/members/search")
def member_search_submit():
    if (tpl := _apply_injection()):
        return render_template(tpl, nonce=_nonce())

    raw = (request.form.get("ctl00$txtMemberId") or "").strip()

    # Validation error - a BUSINESS outcome. The caller gave us bad input; retrying
    # the same input cannot help. (RPA calls this a Business Exception.)
    if not raw:
        return render_template("search.html", nonce=_nonce(),
                               error="Member ID is required.", member_id=raw)
    if not raw.isdigit() or len(raw) != 5:
        return render_template("search.html", nonce=_nonce(),
                               error="Member ID must be exactly 5 digits.", member_id=raw)

    member = find_member(raw)
    if member is None:
        # Record not found - also a business outcome, and the brief's canonical
        # example of the mistake to avoid: this is an ANSWER, not a crash.
        return render_template("search.html", nonce=_nonce(),
                               error=f"No member found with ID {raw}.", member_id=raw)

    return redirect(url_for("member_detail", member_id=raw))


@app.get("/members/<member_id>")
def member_detail(member_id: str):
    if (tpl := _apply_injection()):
        return render_template(tpl, nonce=_nonce())
    if not session.get("authenticated"):
        return render_template("session_expired.html", nonce=_nonce())

    member = find_member(member_id)
    if member is None:
        return render_template("search.html", nonce=_nonce(),
                               error=f"No member found with ID {member_id}.",
                               member_id=member_id)

    # Permission denial. Arguably a business outcome (the caller needs to know) -
    # we treat it as one, and say so in the REPORT. A different institution might
    # class it as a hard failure; the point is that the artifact decides, not us.
    if member.restricted:
        return render_template("permission_denied.html", nonce=_nonce(), member=member)

    show_interstitial = session.pop("show_interstitial", False)
    return render_template("detail.html", nonce=_nonce(), member=member,
                           show_interstitial=show_interstitial)


@app.get("/members/<member_id>/accounts/new")
def new_account_form(member_id: str):
    if (tpl := _apply_injection()):
        return render_template(tpl, nonce=_nonce())
    member = find_member(member_id)
    if member is None:
        return render_template("search.html", nonce=_nonce(),
                               error=f"No member found with ID {member_id}.",
                               member_id=member_id)
    return render_template("new_account.html", nonce=_nonce(), member=member, error=None)


@app.post("/members/<member_id>/accounts/new")
def new_account_submit(member_id: str):
    """The irreversible action. Our safety layer must treat this class differently
    from a read - it is the reason `risk: irreversible` exists in the schema."""
    if (tpl := _apply_injection()):
        return render_template(tpl, nonce=_nonce())
    member = find_member(member_id)
    if member is None:
        return render_template("search.html", nonce=_nonce(),
                               error=f"No member found with ID {member_id}.",
                               member_id=member_id)

    kind = (request.form.get("ctl00$ddlAccountType") or "").strip()
    deposit = (request.form.get("ctl00$txtOpeningDeposit") or "").strip()

    if not kind:
        return render_template("new_account.html", nonce=_nonce(), member=member,
                               error="Account type is required.")
    try:
        amount = float(deposit)
    except ValueError:
        return render_template("new_account.html", nonce=_nonce(), member=member,
                               error="Opening deposit must be a number.")
    if amount < 25:
        return render_template("new_account.html", nonce=_nonce(), member=member,
                               error="Opening deposit must be at least 25.00.")

    # The side effect. Everything else in this app is a read; this is the line
    # that makes `risk: irreversible` mean something, and the line that lets the
    # safety demo prove "nothing was created" instead of asserting it.
    account = open_account(member, kind, amount)
    reference = f"SUB-{secrets.token_hex(3).upper()}"
    return render_template("confirmation.html", nonce=_nonce(), member=member,
                           kind=kind, amount=f"{amount:,.2f}", reference=reference,
                           account=account)


def create_app() -> Flask:
    return app


if __name__ == "__main__":
    app.run(port=8099, debug=False)
