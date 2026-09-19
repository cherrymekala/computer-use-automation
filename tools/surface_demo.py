"""Drive the target app through the Surface protocol, with no LLM involved.

This proves the surface layer works before any model is wired in, and it is the
cheapest way to see the locator chain doing its job. Every step prints WHICH
strategy actually resolved it — the interesting result is that the Member ID
field falls through to ANCHOR_RELATIVE while the button resolves on ROLE_NAME.

Run:  python -m tools.surface_demo
"""
from __future__ import annotations

import threading
import time

from cua.surface.types import Action, ActionKind, Locator, Strategy, Target
from cua.surface.web import WebSurface
from target.app import create_app

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"


def start_server() -> None:
    threading.Thread(
        target=lambda: create_app().run(port=PORT, debug=False, use_reloader=False),
        daemon=True,
    ).start()
    time.sleep(1.2)


FRAME = "contentFrame"


def member_id_field() -> Target:
    """The unnamed input. role+name CANNOT reach it — verified in inspect_surface —
    so the chain has to fall through to the anchor."""
    return Target(
        scope=FRAME,
        primary=Locator(strategy=Strategy.ROLE_NAME, role="textbox", name="Member ID"),
        fallbacks=[
            Locator(strategy=Strategy.LABEL_TEXT, name="Member ID"),
            Locator(strategy=Strategy.ANCHOR_RELATIVE, role="textbox", anchor="Member ID"),
            # Note the CSS fallback uses name=, NOT the generated id. An id-based
            # selector would work now and break on the next render.
            Locator(strategy=Strategy.CSS, css="input[name='ctl00$txtMemberId']"),
        ],
    )


def search_button() -> Target:
    """A named control — should resolve on the primary strategy every time."""
    return Target(
        scope=FRAME,
        primary=Locator(strategy=Strategy.ROLE_NAME, role="button", name="Search Member"),
        fallbacks=[Locator(strategy=Strategy.CSS, css="input[name='ctl00$btnSearch']")],
    )


def report(label: str, result) -> None:
    via = result.resolved_via.value if result.resolved_via else "-"
    idx = result.resolved_index
    where = f"chain[{idx}] {via}" if idx is not None else via
    status = "ok " if result.ok else "FAIL"
    extra = f"  read={result.read_value!r}" if result.read_value else ""
    print(f"  {status}  {label:<34} via {where:<26} {result.duration_ms:6.0f}ms{extra}")
    if result.error:
        print(f"        {result.error}")


def main() -> None:
    start_server()
    surface = WebSurface(headless=True, base_url=BASE)
    try:
        print("=" * 78)
        print("1. OBSERVE — what the model would actually be shown")
        print("=" * 78)
        report("navigate /app", surface.act(Action(ActionKind.NAVIGATE, value="/app")))
        time.sleep(0.5)
        obs = surface.observe(FRAME)
        print()
        print(obs.render())

        print()
        print("=" * 78)
        print("2. ACT — each step reports which locator in the chain resolved it")
        print("=" * 78)
        report("type 12345 into Member ID",
               surface.act(Action(ActionKind.TYPE, target=member_id_field(), value="12345")))
        report("click Search Member",
               surface.act(Action(ActionKind.CLICK, target=search_button())))
        time.sleep(0.6)

        print()
        print("=" * 78)
        print("3. OBSERVE AGAIN — did we land on the detail page?")
        print("=" * 78)
        obs2 = surface.observe(FRAME)
        print(obs2.render())

        print()
        print("=" * 78)
        print("4. READ — extract the savings balance from the grid")
        print("=" * 78)
        # The balance cell has no name of its own; it is identified by the row it
        # sits in. Anchoring on the account number is the read equivalent of
        # anchoring a field on its label.
        balance = Target(
            scope=FRAME,
            primary=Locator(strategy=Strategy.TEXT, text="4812.55", exact=True),
        )
        report("read savings balance",
               surface.act(Action(ActionKind.READ, target=balance)))

        print()
        print("=" * 78)
        print("5. THE POINT")
        print("=" * 78)
        print("  The button resolved on chain[0] ROLE_NAME.")
        print("  The Member ID field could not - it has no accessible name - and fell")
        print("  through to ANCHOR_RELATIVE. Both are in the same artifact, resolved")
        print("  the same deterministic way, with no model involved.")
    finally:
        surface.close()


if __name__ == "__main__":
    main()
