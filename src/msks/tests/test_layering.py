"""The layering contract over the msks package (#387).

The import walk lives in ``scripts/check_import_cycles.py`` (the
commit-time gate); this module loads it so the suite and the hook
share one analyzer. Three assertions:

- **The module-level import graph is acyclic** — the gate's own
  check, asserted here so the suite catches a cycle even when the
  hook was bypassed.
- **Every package-level edge sits on the whitelist below.** A
  package edge is a pair of first segments under ``msks``; a new
  one fails with the ``file:line`` that created it and the set the
  source may import today, so widening the contract is a deliberate
  whitelist edit, not an accident that slipped in.
- **Four GUI presenter modules import nothing from PySide6** —
  the pages' widget modules own every Qt import, and the
  presenters' plain data keeps the parse path off the binding
  (#938, #944, #963, #965; one parametrized guard since #1415,
  consolidated from the four page suites).

The two granularities are both real on purpose: a package-collapsed
pair can hide runtime composition behind an entry-point edge — the
``app`` ↔ ``server`` pair #408 dissolved by relocating the event
hub (``server.events``) to the root leaf ``events.py``; today
``server/main.py → app`` is the one edge between the components.
The table below reads bottom-up, with two sanctioned upward edges:
``server.main`` and ``conformance`` each pull the composer (the
process entry point, and the local check composing the daemon it
inspects). A genuine module cycle fails the first test whatever
the whitelist says.

The whitelist reads bottom-up:

- ``spec`` — the shared leaf vocabulary (#387): value types,
  grammars, predicates; imports nothing from the daemon
- ``identity``, ``storage``, ``configio``, ``events`` — root leaves
  (keys, units, config-file reading and first-run writing; the WSS
  event hub #408, shared by the composition layer and the HTTP
  surface)
- ``model``, ``settings``, ``persist``, ``imagestore``,
  ``secretstore``, ``llm`` — storage and configuration over the
  vocabulary
- ``consent`` — verdict policy over the model
- ``microvm``, ``net`` — the drivers and the data plane; their
  vocabulary (spec types, decided pins, the shared failure class)
  comes from ``spec`` alone (#401: net hands policy translation
  to consent and takes decided values back); microvm reads its
  storage through ``persist`` directly (#407) — routing through
  the package root was the last root edge
- ``interceptor`` — tooling over the drivers' vocabulary: spec
  alone since #407 (the failure class lives in ``spec.failures``,
  so the interceptor's driver edge went with it)
- ``conformance``, ``conformance_args`` — the conformance check
  composes the daemon it inspects; ``conformance_args`` is the
  surface the client shares
- ``server`` — the HTTP surface, orchestrating everything below;
  it reads its version from ``spec.version``, not the package
  root (#407)
- ``app`` — composition; the entry point (``server.main``) pulls
  it, and that is the only edge between the two components since
  #408 (the hub the composer builds is a root leaf)
- ``client`` — the REST client (#397): it imports its own
  siblings, stdlib, third-party packages, and the allowlist
  ``identity``, ``conformance_args``, ``spec``, ``configio``,
  ``agecrypto`` — the shared leaves (the last is #515: the
  client-side unlock unwraps the store's blobs). The local
  ``image check`` runs the standalone conformance entry as a
  child process, so the daemon composition stays out of the
  client process. The allowlist test holds
  the rule (``test_client_imports_stay_within_the_allowlist``);
  widening it is a deliberate edit
  there and in ``ALLOWED_EDGES``.
"""

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "check_import_cycles.py"
)
spec = importlib.util.spec_from_file_location("check_import_cycles", SCRIPT)
assert spec is not None and spec.loader is not None  # the script exists
check_import_cycles = importlib.util.module_from_spec(spec)
sys.modules["check_import_cycles"] = check_import_cycles
spec.loader.exec_module(check_import_cycles)

ALLOWED_EDGES = {
    # app composes the daemon; the hub is a root leaf (#408)
    # #1102: the bridge subsystem's composition seam; its wire
    # vocabulary is the shared spec leaf
    ("app", "bridge"),
    ("bridge", "spec"),
    ("app", "consent"),
    ("app", "events"),
    ("app", "interceptor"),
    ("app", "llm"),
    ("app", "microvm"),
    ("app", "model"),
    ("app", "net"),
    # #808: the proxy subsystem's composition seam
    ("app", "proxies"),
    ("app", "secretstore"),
    ("app", "settings"),
    # client: the REST consumer — only the shared-leaf allowlist
    # (#397; enforced separately by the client test below; the
    # agecrypto edge is #515's client-side unlock unwrap)
    ("client", "agecrypto"),
    ("client", "configio"),
    ("client", "conformance_args"),
    ("client", "identity"),
    ("client", "spec"),
    # root leaves
    ("config", "settings"),
    ("config", "configio"),
    # #1457: the daemon's config-file path hoisted to the spec leaf
    # the host-setup tools share — this module imports the one name
    # it defined before the hoist, from the module that defines it now
    ("config", "spec"),
    # the local conformance check composes the daemon it inspects
    ("conformance", "app"),
    ("conformance", "conformance_args"),
    ("conformance", "imagestore"),
    ("conformance", "microvm"),
    ("conformance", "settings"),
    # verdict policy over the model, vocabulary from spec
    ("consent", "model"),
    ("consent", "spec"),
    # interceptor: vocabulary from spec (#407 pruned the driver
    # edge); the probe service reuses the proxy's per-tap listener
    # wrapper and the resolver answers the probe name (#424)
    ("interceptor", "llm"),
    # #514: the swap path's cold-cache refusal — the named
    # locked error from the unlock-cache leaf.
    ("interceptor", "secretcache"),
    ("interceptor", "spec"),
    # the local driver: vocabulary and storage read directly
    # (#407); it mints the workspace's interceptor CA at create so
    # the seed disk carries it (#424/#200). #672: the host-share
    # gates re-read at spawn.
    ("microvm", "hostshares"),
    ("microvm", "interceptor"),
    ("microvm", "persist"),
    ("microvm", "spec"),
    # the ORM's vocabulary; #514: the blob staleness hash lives
    # with the key vocabulary in the crypto leaf.
    ("model", "agecrypto"),
    ("model", "spec"),
    # #672: the host-share gates' leaf — mounted-roots
    # enumeration and the two-gate validation, over the mount
    # vocabulary.
    ("hostshares", "spec"),
    # the data plane: vocabulary and decided pins from spec alone
    # (#401 — the consent side decides, net applies)
    ("net", "spec"),
    # seeding and volume bookkeeping; the failure class is
    # spec vocabulary since #401, imported from there since #407
    ("persist", "identity"),
    ("persist", "spec"),
    # the secret store's vocabulary over the crypto leaf (#513,
    # #514 — the blob helpers); the agefile-era model edge went
    # with the store's retirement.
    ("secretstore", "agecrypto"),
    # #514: the store owns the unlock-time plaintext cache and
    # raises the mint's named refusal from the same leaf.
    ("secretstore", "secretcache"),
    # the image catalog's ref grammar comes from the leaf vocabulary
    ("imagestore", "spec"),
    # the HTTP surface orchestrates; main.py pulls the composer,
    # the hub relay comes from the events root leaf (#408)
    ("server", "app"),
    # #1102: the relay route reads the bridge's own refusal
    # class (rows' websocket resolver owns the model vocabulary)
    ("server", "bridge"),
    # #689: the macOS setup tool writes the client's own config —
    # the path resolution, the first-run template it may replace,
    # and the validated read come from the module that owns them
    # (hostsetup_macos, the tool's entry module; no daemon path
    # imports the client).
    ("server", "client"),
    ("server", "config"),
    ("server", "events"),
    # #672: the set-time and start-time host-share gates.
    ("server", "hostshares"),
    ("server", "identity"),
    ("server", "imagestore"),
    ("server", "microvm"),
    ("server", "model"),
    ("server", "persist"),
    # #808: the proxy routes read the direction-shaped bind and
    # target defaults the create path applies
    ("server", "proxies"),
    # #514: the pending/unlock routes and the lock indicators
    # read the unlock-cache leaf's error vocabulary.
    ("server", "secretcache"),
    ("server", "secretstore"),
    ("server", "settings"),
    ("server", "spec"),
    ("server", "storage"),
    # settings parse against the spec vocabulary
    ("settings", "spec"),
}


# The client-isolation allowlist (#397): the packages outside
# ``client`` its modules may import. Widening this is a deliberate
# contract edit — a new entry needs a shared-leaf reason, not a
# convenience import. ``agecrypto`` joined with #515: the unlock
# decrypts the store's blobs client-side, and the leaf (stdlib
# and ``cryptography`` alone) is the shared unwrap primitive the
# daemon's encrypt path and the client's decrypt path both use.
CLIENT_ALLOWED = {
    "agecrypto",
    "configio",
    "conformance_args",
    "identity",
    "spec",
}


# Four GUI presenter modules stay Qt-free (#938, #944, #963,
# #965): each page's widget module owns every Qt import, and
# the presenter's plain data keeps the coverage gate — and a
# base install's parse path, through the package init's pin —
# off the binding. The four are the presenters whose page
# suites each held their own copy of this guard before the
# consolidation, not every Qt-free presenter under client/gui;
# the test-audit campaign (#1415) folded the four into this one
# parametrized declaration, the import-discipline suite being
# the contract's canonical owner.
QT_FREE_PRESENTERS = (
    "client/gui/rows.py",
    "client/gui/imagerows.py",
    "client/gui/secretrows.py",
    "client/gui/detail.py",
)


@pytest.mark.parametrize("rel", QT_FREE_PRESENTERS)
def test_the_presenter_modules_import_nothing_from_pyside6(rel: str) -> None:
    """One presenter module stays Qt-free: no import root in its
    source resolves under PySide6."""
    path = check_import_cycles.PKG_ROOT / rel
    tree = ast.parse(path.read_text())
    roots = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    roots |= {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert not any(root.split(".")[0] == "PySide6" for root in roots), (
        f"{rel} imports PySide6 — the page's widget module owns every Qt"
        " import, and the presenter's plain data keeps the parse path off"
        " the binding"
    )


def test_client_imports_stay_within_the_allowlist():
    found: dict[str, list[str]] = {}
    for path, lineno, src, dst in check_import_cycles.intra_package_imports():
        if check_import_cycles.package_of(src) != "client":
            continue
        dst_pkg = check_import_cycles.package_of(dst)
        if dst_pkg != "client":
            site = f"{path.relative_to(check_import_cycles.PKG_ROOT)}:{lineno}"
            found.setdefault(dst_pkg, []).append(site)

    extra = set(found) - CLIENT_ALLOWED
    unused = CLIENT_ALLOWED - set(found)
    if extra or unused:
        lines = ["client imports outside the isolation allowlist (#397):"]
        for pkg in sorted(extra):
            sites = ", ".join(sorted(set(found[pkg])))
            lines.append(
                f"  client -> {pkg} at {sites} — the"
                " client is a standalone REST consumer; import the API's"
                " data, or extend CLIENT_ALLOWED in test_layering.py with a"
                " shared-leaf reason"
            )
        for pkg in sorted(unused):
            lines.append(
                f"  {pkg} is allowlisted but no client import uses it —"
                " prune it so the contract matches the tree"
            )
        assert False, "\n".join(lines)


def test_module_import_graph_is_acyclic():
    cycle = check_import_cycles.find_cycle()
    assert cycle is None, (
        "module import cycle in the msks package "
        f"(#387 closed these): {' -> '.join(cycle)} — reproduce with"
        " scripts/check_import_cycles.py"
    )


def test_package_edges_are_whitelisted():
    found: dict[tuple[str, str], list[str]] = {}
    root = check_import_cycles.PKG_ROOT
    for path, lineno, src, dst in check_import_cycles.intra_package_imports():
        src_pkg = check_import_cycles.package_of(src)
        dst_pkg = check_import_cycles.package_of(dst)
        if src_pkg != dst_pkg:
            site = f"{path.relative_to(root)}:{lineno}"
            found.setdefault((src_pkg, dst_pkg), []).append(site)

    unknown = {
        pair: sites
        for pair, sites in found.items()
        if pair not in ALLOWED_EDGES
    }
    stale = set(ALLOWED_EDGES) - set(found)
    if unknown or stale:
        lines = ["package edges outside the layering whitelist (#387):"]
        for (src, dst), sites in sorted(unknown.items()):
            allowed = sorted(d for s, d in ALLOWED_EDGES if s == src)
            site_list = ", ".join(sorted(set(sites)))
            lines.append(
                f"  {src} -> {dst} at {site_list}; {src} may"
                f" import: {', '.join(allowed) or '(nothing)'} — import from"
                " one of those, or widen the whitelist in test_layering.py"
                " deliberately"
            )
        for src, dst in sorted(stale):
            lines.append(
                f"  {src} -> {dst} is whitelisted but no such edge exists —"
                " prune it so the contract matches the tree"
            )
        assert False, "\n".join(lines)
