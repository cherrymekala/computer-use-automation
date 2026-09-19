"""The invariant: no model is reachable from the replay engine.

"Replay is deterministic and does not call an LLM" is the central claim of this
system. A README sentence is not evidence of it and a code review is not a
guarantee of it — someone adds one import six months from now and the claim
silently becomes false.

So it is checked two ways, because each catches what the other misses:

  STATIC   walk the import graph from cua.replay.engine through every first-party
           module it reaches, and assert no forbidden package is named anywhere.
           Catches a lazy import inside a function, which never executes during a
           passing test run and so never appears in sys.modules.

  DYNAMIC  import the engine in a clean subprocess and inspect sys.modules.
           Catches the case the static walk cannot see: a forbidden package
           pulled in transitively by a dependency we did import.

Both have to pass. Between them, the only way to break the invariant without
failing a test is to invoke a model over a raw socket, which is not an accident
anyone has by mistake.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: Anything that can reach a model, plus the transports one would reach it over.
#: Matched as DOTTED PREFIXES, not top-level packages, and that precision is the
#: point: `urllib.request` opens a connection and is forbidden, while
#: `urllib.parse` is string manipulation and is exactly what the safety layer
#: should be using to parse an origin rather than hand-rolling a URL parser.
#: A blunter rule would have pushed a security check into hand-written regex,
#: which is the worst possible place to save an import.
FORBIDDEN = (
    "openai", "anthropic", "cohere", "google.generativeai", "mistralai", "litellm",
    "langchain", "langgraph", "llama_index", "transformers",
    "torch", "ollama", "instructor", "dspy",
    "httpx", "requests", "aiohttp", "urllib3", "urllib.request", "http.client",
    "socket", "ssl", "asyncio",
)


def _forbidden(module: str) -> bool:
    return any(module == f or module.startswith(f + ".") for f in FORBIDDEN)

#: The first-party package the engine is allowed to reach into. Anything outside
#: this is a third-party import and gets checked by name.
FIRST_PARTY = "cua"


def _module_path(dotted: str) -> Path | None:
    candidate = REPO / Path(*dotted.split(".")).with_suffix(".py")
    return candidate if candidate.exists() else None


def _imports(path: Path) -> set[str]:
    """Every module named by an import in this file, absolute and relative alike."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = ".".join(path.relative_to(REPO).with_suffix("").parts[:-1])
    found: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:                       # `from ..surface.types import ...`
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)] or [FIRST_PARTY]
                found.add(".".join([*base, node.module] if node.module else base))
            elif node.module:
                found.add(node.module)
    return found


def _reachable(entry: str) -> set[str]:
    """Transitive closure of imports, following first-party modules into their
    own source. Third-party modules are recorded but not descended into — for
    those, the DYNAMIC half of this test does the work."""
    seen: set[str] = set()
    queue = [entry]
    while queue:
        dotted = queue.pop()
        if dotted in seen:
            continue
        seen.add(dotted)
        path = _module_path(dotted)
        if path is None:
            continue
        for imported in _imports(path):
            if imported not in seen:
                queue.append(imported)
    return seen


def test_no_forbidden_import_is_reachable_from_the_replay_engine():
    reachable = _reachable("cua.replay.engine")

    # Sanity: the walk actually walked. A crawler that silently finds nothing
    # would make this test pass forever while checking nothing.
    assert "cua.artifact.models" in reachable
    assert "cua.surface.types" in reachable
    # The safety layer is reachable and must stay reachable: the guardrails are
    # not optional decoration bolted on outside the engine.
    assert "cua.safety.policy" in reachable

    offenders = {m for m in reachable if _forbidden(m)}
    assert not offenders, (
        f"replay must not be able to reach a model, but these are imported: "
        f"{sorted(offenders)}")


def test_no_forbidden_module_is_loaded_when_the_engine_is_imported():
    probe = (
        "import sys, json;"
        "import cua.replay.engine;"
        "print(json.dumps(sorted(sys.modules)))"
    )
    proc = subprocess.run([sys.executable, "-c", probe], cwd=REPO,
                          capture_output=True, text=True, check=True)
    loaded = __import__("json").loads(proc.stdout.strip().splitlines()[-1])

    # `socket` and `ssl` arrive with the standard library itself, so naming them
    # here would make the dynamic half unfalsifiable — it would fail on a clean
    # repo and teach nobody anything. The static half is what guards those: the
    # engine's own sources, and everything they reach, may not name them.
    stdlib_noise = {"socket", "ssl", "asyncio"}
    offenders = {m for m in loaded if _forbidden(m) and m.split(".")[0] not in stdlib_noise}
    assert not offenders, f"importing the replay engine loaded: {sorted(offenders)}"


def test_the_surface_protocol_module_is_model_free_too():
    """The engine's escape hatch would be a Surface that calls a model on its
    behalf, so the protocol it is written against is checked as well."""
    offenders = {m for m in _reachable("cua.surface.base") if _forbidden(m)}
    assert not offenders, sorted(offenders)


def test_the_safety_layer_cannot_reach_a_model_either():
    """A guard that could ask a model whether to approve something would be a
    guard an injected page could talk its way past."""
    offenders = {m for m in _reachable("cua.safety.policy") if _forbidden(m)}
    assert not offenders, sorted(offenders)
