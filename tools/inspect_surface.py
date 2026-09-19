"""Dump what the accessibility tree actually exposes for the target app.

This exists because D2 in the SPEC ("accessibility tree first") is a claim about
reality, and claims about reality should be checked rather than asserted. It also
stays useful while building the surface layer: when a locator fails, the first
question is always "what does the tree actually say is there?"

Run:  python -m tools.inspect_surface
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from playwright.sync_api import sync_playwright

from target.app import create_app

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"


def _serve() -> None:
    create_app().run(port=PORT, debug=False, use_reloader=False)


def start_server() -> None:
    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    time.sleep(1.2)


def main() -> None:
    start_server()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{BASE}/app")
        page.wait_for_timeout(600)

        frame = page.frame(name="contentFrame")
        assert frame is not None, "content frame not found"

        print("=" * 72)
        print("ARIA SNAPSHOT — search page, inside contentFrame")
        print("=" * 72)
        # page.accessibility was removed in modern Playwright. aria_snapshot() is
        # the replacement and is a better fit for us anyway: it returns a compact
        # role + accessible-name tree as TEXT, which is exactly the observation
        # format the discovery loop wants to hand an LLM - no DOM, no HTML, no
        # CSS. It is also the same shape of information a desktop accessibility
        # API would give us, which is what keeps the surface seam honest.
        print(frame.locator("body").aria_snapshot())

        print()
        print("=" * 72)
        print("THE THREE CLAIMS IN SPEC D2")
        print("=" * 72)

        # Claim 1: submit buttons get an accessible name for free, from value=
        btn = frame.get_by_role("button", name="Search Member")
        print(f"  1. named button   role=button name='Search Member' -> "
              f"found={btn.count()}  {'PASS' if btn.count() == 1 else 'FAIL'}")

        # Claim 2: the labelled input resolves cleanly by role+name
        branch = frame.get_by_role("textbox", name="Branch code")
        print(f"  2. labelled input role=textbox name='Branch code' -> "
              f"found={branch.count()}  {'PASS' if branch.count() == 1 else 'FAIL'}")

        # Claim 3: the UNLABELLED input has a role but no accessible name,
        #          so role+name cannot reach it and a fallback is required
        by_name = frame.get_by_role("textbox", name="Member ID")
        all_textboxes = frame.get_by_role("textbox")
        print(f"  3. unnamed input  role=textbox name='Member ID'  -> "
              f"found={by_name.count()}  "
              f"{'PASS (correctly unreachable)' if by_name.count() == 0 else 'FAIL'}")
        print(f"     total textboxes on the page: {all_textboxes.count()}")

        print()
        print("=" * 72)
        print("ID INSTABILITY — the reason CSS id selectors cannot be recorded")
        print("=" * 72)
        ids = []
        for i in range(3):
            frame.goto(f"{BASE}/members/search")
            el_id = frame.locator("input[name='ctl00$txtMemberId']").get_attribute("id")
            ids.append(el_id)
            print(f"  render {i + 1}: id = {el_id}")
        print(f"  all different: {len(set(ids)) == 3}  "
              f"{'PASS' if len(set(ids)) == 3 else 'FAIL'}")

        browser.close()


if __name__ == "__main__":
    main()
