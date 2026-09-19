"""Playwright implementation of the Surface protocol.

This is the only file in the system that knows a browser exists. Everything above
it speaks roles, names and anchors.

Two implementation choices worth defending:

1. **`ref` is `"{role}#{index}"`.** A ref has to be something the discovery model
   can point at ("click button#0") and something we can deterministically turn
   back into a real control. Encoding role and position does both, and it means
   anchor resolution and observation share one code path — what the model saw is
   literally what replay resolves. The alternative, handing out opaque ids backed
   by a dict of element handles, works during discovery and is meaningless on the
   next page load.

2. **Anchor resolution re-observes rather than building XPath.** An XPath like
   `//td[.='Member ID']/following-sibling::td[1]//input` would be faster and is
   what most implementations reach for — but it hard-codes a table layout into
   the locator, which is exactly the DOM dependency D2 exists to avoid. Instead
   we re-run `observe()`, find the element whose computed anchors match, and use
   its ref. Slower by one observation; portable to any surface that can report
   "what text sits near this control".
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from playwright.sync_api import Frame, Locator as PwLocator, Page, sync_playwright

from .types import (
    Action,
    ActionKind,
    ActionResult,
    Element,
    Locator,
    Observation,
    Strategy,
    Target,
)

#: Roles that represent something a user can act on. Anything else is layout.
#: This list is the "filter to interactive elements" decision made concrete —
#: without it, our target app reports ~45 tree nodes for a page with 4 controls.
INTERACTIVE_ROLES: tuple[str, ...] = (
    "button", "link", "textbox", "searchbox", "combobox", "listbox",
    "checkbox", "radio", "spinbutton", "menuitem", "tab", "option",
)

#: Anything longer than this is prose or a layout-table wrapper swallowing the
#: whole page, not a state marker worth asserting on.
MARKER_MAX_CHARS = 90

_NAME_RE = re.compile(r'^-\s*\S+\s+"(.*)"\s*$')


def _parse_aria_name(snapshot: str) -> str:
    """Pull the accessible name out of an element-level aria_snapshot.

    Playwright returns `- textbox "Branch code"` when a control has a name and
    `- textbox` when it does not. That second case is the one that matters: it is
    how we detect the unnamed controls that need an anchor.
    """
    first = (snapshot or "").strip().splitlines()[0] if snapshot else ""
    m = _NAME_RE.match(first.strip())
    return m.group(1) if m else ""


# JS that answers "what text identifies this control?" for a web surface.
# The concept — nearby labelling text — is surface-agnostic; this implementation
# of it is not, and that is correct: computing anchors is the Surface's job.
_ANCHORS_JS = """
(el) => {
  const out = [];
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

  // 1. An explicit <label for>. Strongest signal when present.
  if (el.id) {
    const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    if (lab) out.push(clean(lab.innerText));
  }
  // 2. The cell immediately to the left. THE common legacy layout: a label cell
  //    and a field cell, with no programmatic association between them.
  const cell = el.closest('td, th');
  if (cell && cell.previousElementSibling) {
    out.push(clean(cell.previousElementSibling.innerText));
  }
  // 3. A wrapping label with no `for`.
  const wrapping = el.closest('label');
  if (wrapping) out.push(clean(wrapping.innerText));

  return [...new Set(out)].filter(t => t && t.length <= 60).slice(0, 3);
}
"""

# The same computation applied to many elements in one round trip. Resolving a
# grid cell by anchor otherwise means two CDP calls per candidate row, which on a
# forty-cell table is the difference between 40ms and most of a second.
_ANCHORS_BATCH_JS = f"(els) => els.map({_ANCHORS_JS})"

# Short visible text that is not inside an interactive control. These become the
# things a checkpoint can assert on. Our target app has no headings at all, so
# text is the only state signal available — which is also true on most desktop
# surfaces.
#
# The visibility check is load-bearing, and was added after a live failure rather
# than in anticipation. Our target app dismisses its maintenance modal by setting
# display:none, and a TreeWalker happily keeps returning the text inside it — so
# the recovery dismissed the modal, re-observed, still "saw" System Notice, and
# looped until it gave up. An automation that asserts on text nobody can see will
# fail in exactly this way: correctly, invisibly and forever.
_MARKERS_JS = """
() => {
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const skip = new Set(['SCRIPT','STYLE','A','BUTTON','INPUT','SELECT','TEXTAREA','OPTION','LABEL']);
  const visible = (el) => el.checkVisibility
      ? el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
      : !!(el.offsetParent || el.getClientRects.length);
  const out = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walk.nextNode())) {
    const parent = n.parentElement;
    if (!parent || skip.has(parent.tagName)) continue;
    if (parent.closest('a, button, label')) continue;
    if (!visible(parent)) continue;
    const t = clean(n.nodeValue);
    if (t.length >= 2 && t.length <= MAXLEN) out.push(t);
  }
  return [...new Set(out)];
}
""".replace("MAXLEN", str(MARKER_MAX_CHARS))


# Label/value pairs, for READ targets. The value cell in a legacy layout has no
# name of its own and is identified entirely by the cell to its left — the same
# relationship `_ANCHORS_JS` computes for inputs, which is why a single anchor
# strategy covers both "the field labelled X" and "the value next to X".
_READABLES_JS = """
() => {
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const out = [];
  for (const cell of document.querySelectorAll('td, th')) {
    const prev = cell.previousElementSibling;
    if (!prev) continue;
    if (cell.querySelector('input, select, textarea, button, a, table')) continue;
    if (prev.querySelector('table')) continue;
    // A <th> is a column label, never a value. Without this the header row of a
    // grid reports "Account Number = Type", "Type = Balance" — pairs that read
    // like data and are nothing of the kind.
    if (cell.tagName === 'TH') continue;
    const label = clean(prev.innerText);
    const value = clean(cell.innerText);
    if (!label || !value) continue;
    if (label.length > 40 || value.length > 60) continue;
    out.push([label, value]);
  }
  return out.slice(0, 40);
}
"""


class WebSurface:
    """A browser, exposed through the Surface protocol."""

    surface_id = "web"

    def __init__(self, *, headless: bool = True, base_url: str | None = None,
                 evidence_dir: Path | None = None, cdp_port: int | None = None) -> None:
        self._pw = sync_playwright().start()
        args = [f"--remote-debugging-port={cdp_port}"] if cdp_port else []
        self._browser = self._pw.chromium.launch(headless=headless, args=args)
        # With a debugging port, a browser launched this way already has a default
        # context, and a NEW context would be invisible to anyone attaching over
        # CDP — separate cookie jar, separate everything. Using the default one is
        # what makes "the human operates the same session" true rather than
        # approximately true.
        self._context = (self._browser.contexts[0] if cdp_port and self._browser.contexts
                         else self._browser.new_context())
        self._page: Page = (self._context.pages[0] if self._context.pages
                            else self._context.new_page())
        self.base_url = base_url
        self.evidence_dir = evidence_dir
        self.cdp_port = cdp_port

    @property
    def cdp_endpoint(self) -> str | None:
        """Where a human attaches. None when the browser was not launched with a
        debugging port — escalation then has nothing to hand out, and says so
        rather than pretending."""
        return f"http://127.0.0.1:{self.cdp_port}" if self.cdp_port else None

    def session_fingerprint(self) -> dict[str, str]:
        """Identity of the exact tab being driven, plus whatever proves state.

        Recorded either side of a handoff. The claim "a person operated the same
        session" is only worth making if it can be falsified: a relaunched browser
        has a different target id and an empty cookie jar, and both show up here.
        """
        out: dict[str, str] = {"url": self._page.url}
        try:
            cdp = self._context.new_cdp_session(self._page)
            out["target_id"] = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
            cdp.detach()
        except Exception:
            out["target_id"] = "unavailable"
        try:
            out["cookies"] = ",".join(sorted(
                c["name"] for c in self._context.cookies()))
        except Exception:
            out["cookies"] = "unavailable"
        return out

    # -- scope resolution ---------------------------------------------------

    def _frame(self, scope: str) -> Frame | None:
        """A `scope` is a frame on web and would be a window on desktop.

        "main" means the top-level document. Anything else is a named frame. Our
        target app does all its work inside `contentFrame`, so a locator that
        forgets its scope simply does not resolve — which is the point of having
        exercised it.

        Returns None rather than raising when the scope is absent. That is not
        defensive coding: a capability recorded against a page with an iframe,
        replayed after the app was restructured to drop it, is EXACTLY the drift
        this system exists to survive — and the Surface protocol says an expected
        failure comes back as a value. This raised a LookupError straight out of
        the engine until a real run found it.
        """
        if scope in ("", "main"):
            return self._page.main_frame
        frame = self._page.frame(name=scope)
        if frame is None:
            # A frame that has not loaded yet is a timing problem, so give it a
            # moment before concluding it is not there.
            self._page.wait_for_timeout(300)
            frame = self._page.frame(name=scope)
        return frame

    def scopes(self) -> tuple[str, ...]:
        return tuple(f.name for f in self._page.frames if f.name) or ("main",)

    # -- observation --------------------------------------------------------

    def observe(self, scope: str = "main") -> Observation:
        frame = self._frame(scope)
        if frame is None:
            # An honest empty answer: the scope is not here, so there is nothing
            # in it. The page's own URL is still reported, because "where are we"
            # is exactly what someone debugging this needs to know.
            return Observation(location=self._page.url, title=self._page.title(),
                               elements=(), markers=(), scopes=self.scopes(),
                               meta={"surface": self.surface_id, "scope": scope,
                                     "error": f"no scope named {scope!r}"})
        elements: list[Element] = []

        for role in INTERACTIVE_ROLES:
            loc = frame.get_by_role(role)  # type: ignore[arg-type]
            try:
                count = loc.count()
            except Exception:
                continue
            for i in range(count):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    name = _parse_aria_name(el.aria_snapshot())
                    # Anchors are only needed when the control has no name of its
                    # own — which is exactly the case ROLE_NAME cannot reach.
                    anchors: tuple[str, ...] = ()
                    if not name:
                        handle = el.element_handle()
                        if handle is not None:
                            anchors = tuple(frame.evaluate(_ANCHORS_JS, handle) or ())
                    elements.append(Element(
                        ref=f"{role}#{i}",
                        role=role,
                        name=name,
                        scope=scope,
                        value=el.input_value() if role in ("textbox", "searchbox") else None,
                        enabled=el.is_enabled(),
                        anchors=anchors,
                    ))
                except Exception:
                    # A control that vanished mid-observation is normal on a live
                    # page. Skip it rather than failing the whole observation.
                    continue

        try:
            markers = tuple(frame.evaluate(_MARKERS_JS) or ())
        except Exception:
            markers = ()
        try:
            readables = tuple((a, b) for a, b in (frame.evaluate(_READABLES_JS) or ()))
        except Exception:
            readables = ()

        return Observation(
            location=frame.url,
            title=self._page.title(),
            elements=tuple(elements),
            markers=markers,
            readables=readables,
            scopes=self.scopes(),
            meta={"surface": self.surface_id, "scope": scope},
        )

    # -- targeting ----------------------------------------------------------

    def _build(self, frame: Frame, loc: Locator, scope: str) -> PwLocator | None:
        """Turn one Locator into a Playwright locator, or None if unbuildable."""
        if loc.strategy is Strategy.ROLE_NAME:
            if not loc.role:
                return None
            return frame.get_by_role(loc.role, name=loc.name, exact=loc.exact)  # type: ignore[arg-type]

        if loc.strategy is Strategy.LABEL_TEXT:
            if not loc.name:
                return None
            return frame.get_by_label(loc.name, exact=loc.exact)

        if loc.strategy is Strategy.TEXT:
            if not loc.text:
                return None
            return frame.get_by_text(loc.text, exact=loc.exact)

        if loc.strategy is Strategy.CSS:
            if not loc.css:
                return None
            return frame.locator(loc.css)

        if loc.strategy is Strategy.ANCHOR_RELATIVE:
            return self._build_from_anchor(frame, loc, scope)

        return None

    def _build_from_anchor(self, frame: Frame, loc: Locator, scope: str) -> PwLocator | None:
        """Find the element identified by nearby text.

        Matches against the same anchor computation used during observation, so
        discovery and replay agree by construction. See the module docstring for
        why this is preferred over generating an XPath.
        """
        if not loc.anchor:
            return None
        if loc.role:
            return self._anchor_within_role(frame, loc)
        return self._anchor_within_observation(loc, scope)

    def _anchor_within_role(self, frame: Frame, loc: Locator) -> PwLocator | None:
        """Search every element of a role, not only the ones an Observation kept.

        This exists because of READ targets. An Observation is filtered to
        interactive controls — that is the right filter for deciding what to DO,
        and the wrong one for deciding what to READ, because the thing you read is
        almost always a grid cell, which is not interactive and so never appears
        there. "The cell to the right of the cell that says Savings" is precisely
        the read equivalent of anchoring a field on its label, and it has to work
        for the same reason: the value cell has no name of its own.
        """
        wanted = _normalise(loc.anchor or "")
        candidates = frame.get_by_role(loc.role, exact=True)  # type: ignore[arg-type]
        try:
            handles = [h for h in (candidates.nth(i).element_handle()
                                   for i in range(candidates.count())) if h is not None]
            anchor_sets = frame.evaluate(_ANCHORS_BATCH_JS, handles) or []
        except Exception:
            return None
        hits = [i for i, anchors in enumerate(anchor_sets)
                if any(_anchor_matches(wanted, a) for a in anchors or ())]
        # Same rule as everywhere else: exactly one, or nothing.
        return candidates.nth(hits[0]) if len(hits) == 1 else None

    def _anchor_within_observation(self, loc: Locator, scope: str) -> PwLocator | None:
        """Role-less anchoring: 'whatever control sits next to this text'."""
        wanted = _normalise(loc.anchor or "")
        frame = self._frame(scope)
        if frame is None:
            return None
        obs = self.observe(scope)
        matches = [e for e in obs.elements
                   if any(_anchor_matches(wanted, a) for a in e.anchors)]
        if len(matches) != 1:
            # Zero means the anchor text is gone. More than one means the anchor
            # is not discriminating. Both are resolution failures — we do not
            # guess, because guessing is how automation acts on the wrong field.
            return None
        role, _, idx = matches[0].ref.partition("#")
        return frame.get_by_role(role, exact=True).nth(int(idx))  # type: ignore[arg-type]

    def resolve(self, target: Target) -> tuple[int, int] | None:
        frame = self._frame(target.scope)
        if frame is None:
            return None
        for index, loc in enumerate(target.chain()):
            built = self._build(frame, loc, target.scope)
            if built is None:
                continue
            try:
                count = built.count()
            except Exception:
                continue
            # Exactly one, or nothing. Ambiguity is failure, not a coin toss.
            if count == 1:
                return index, count
        return None

    def identify(self, target: Target) -> str | None:
        """Map a target back to the `ref` of the element it resolves to.

        Implemented by comparing element handles against the current observation
        rather than by re-deriving a role and index: the target may resolve
        through a CSS locator, which carries no role information at all, so there
        is nothing to compare unless we compare the elements themselves.
        """
        located = self._locate(target)
        if located is None:
            return None
        el, _, _ = located
        try:
            handle = el.element_handle()
            if handle is None:
                return None
            frame = self._frame(target.scope)
            if frame is None:
                return None
            for element in self.observe(target.scope).elements:
                role, _, idx = element.ref.partition("#")
                other = frame.get_by_role(role, exact=True).nth(int(idx))  # type: ignore[arg-type]
                other_handle = other.element_handle()
                if other_handle is not None and handle.evaluate(
                        "(a, b) => a === b", other_handle):
                    return element.ref
        except Exception:
            return None
        return None

    def stable_selector(self, ref: str, scope: str = "main") -> str | None:
        """A CSS selector that will still mean something on the next render.

        Web-specific, hence the optional protocol — and narrow on purpose. It only
        ever returns a `name=` selector, because `name` is the one attribute a
        legacy form is guaranteed to keep: it is what the server reads on POST.
        The `id` is explicitly never used, since this app regenerates it on every
        render, which is exactly how an id-based recording works once and then
        never again.
        """
        frame = self._frame(scope)
        if frame is None:
            return None
        role, _, idx = ref.partition("#")
        try:
            el = frame.get_by_role(role, exact=True).nth(int(idx))  # type: ignore[arg-type]
            name_attr = el.get_attribute("name")
        except Exception:
            return None
        if not name_attr:
            return None
        escaped = name_attr.replace("\\", "\\\\").replace("'", "\\'")
        return f"[name='{escaped}']"

    def _locate(self, target: Target) -> tuple[PwLocator, int, Strategy] | None:
        frame = self._frame(target.scope)
        if frame is None:
            return None
        for index, loc in enumerate(target.chain()):
            built = self._build(frame, loc, target.scope)
            if built is None:
                continue
            try:
                if built.count() == 1:
                    return built, index, loc.strategy
            except Exception:
                continue
        return None

    # -- acting -------------------------------------------------------------

    def act(self, action: Action) -> ActionResult:
        started = time.perf_counter()

        def done(ok: bool, *, via: Strategy | None = None, idx: int | None = None,
                 read: str | None = None, error: str | None = None) -> ActionResult:
            return ActionResult(
                ok=ok, action=action, resolved_via=via, resolved_index=idx,
                read_value=read, error=error,
                duration_ms=(time.perf_counter() - started) * 1000,
            )

        if action.kind is ActionKind.NAVIGATE:
            url = action.value or ""
            if self.base_url and url.startswith("/"):
                url = self.base_url.rstrip("/") + url
            try:
                self._page.goto(url, timeout=action.timeout_ms)
                return done(True)
            except Exception as exc:
                return done(False, error=f"navigate failed: {type(exc).__name__}: {exc}")

        if action.target is None:
            return done(False, error=f"{action.kind.value} requires a target")

        located = self._locate(action.target)
        if located is None:
            # Deliberately not an exception: an unresolvable target is a normal
            # runtime outcome that the replay engine has to classify, not a bug.
            return done(False, error=(
                f"target did not resolve in scope {action.target.scope!r}; "
                f"tried: {' -> '.join(l.describe() for l in action.target.chain())}"))

        el, idx, via = located
        try:
            if action.kind is ActionKind.CLICK:
                el.click(timeout=action.timeout_ms)
            elif action.kind is ActionKind.TYPE:
                el.fill(action.value or "", timeout=action.timeout_ms)
            elif action.kind is ActionKind.SELECT:
                el.select_option(action.value or "", timeout=action.timeout_ms)
            elif action.kind is ActionKind.READ:
                text = (el.input_value() if via is Strategy.ROLE_NAME and el.get_attribute("value") is not None
                        else el.inner_text())
                return done(True, via=via, idx=idx, read=(text or "").strip())
            elif action.kind is ActionKind.WAIT_FOR:
                el.wait_for(state="visible", timeout=action.timeout_ms)
            return done(True, via=via, idx=idx)
        except Exception as exc:
            return done(False, via=via, idx=idx,
                        error=f"{action.kind.value} failed: {type(exc).__name__}: {exc}")

    # -- evidence (SupportsEvidence) ---------------------------------------

    def screenshot(self, path: str) -> str | None:
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(target), full_page=True)
            return str(target)
        except Exception:
            return None

    def snapshot_raw(self, scope: str = "main") -> str | None:
        try:
            frame = self._frame(scope)
            return frame.locator("body").aria_snapshot() if frame else None
        except Exception:
            return None

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        for shut in (self._context.close, self._browser.close, self._pw.stop):
            try:
                shut()
            except Exception:
                pass


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _anchor_matches(wanted: str, candidate: str) -> bool:
    """Anchor text is matched leniently on purpose.

    A label cell may render as "Member ID" in one tenant's configuration and
    "Member ID:" or "Member Id" in another. Exact matching would make an artifact
    tenant-specific for no good reason, and the anchor only has to be
    discriminating within one page — which `_build_from_anchor` enforces by
    requiring a unique match.
    """
    c = _normalise(candidate)
    return wanted == c or wanted in c or c in wanted
