"""The client dependency set's gates (#1451).

The macOS app bundle (#1447) freezes a subset install: everything
the CLI, the TUI, and the GUI import, and nothing the daemon alone
imports. ``pyproject.toml`` declares that set as the ``client``
dependency group; three gates hold it to the tree:

* the declared gate — every third-party name the client tree
  imports is a group entry (and every group entry is either
  imported or on the justified list), so the group and the code
  cannot drift apart;
* the import gate — with the daemon-only names import-blocked,
  every module under the tree still imports: a client file that
  starts importing a daemon dependency fails here, not the bundle
  build;
* the wheel gate — every package the lock resolves into the
  group's closure ships a pure or macOS arm64/universal2 wheel at
  the locked version, so the bundle's subset install never builds
  from source.

The suite runs these through
``src/msks/tests/test_client_deps.py``; the macOS verify job
(``macos.yml``) runs this script directly against a venv holding
only the client group, where the import gate pins the other half —
that everything the tree needs is actually in the group.

The script imports only the stdlib so that bare environment can
run it too. Exit status: 0 all gates hold, 1 a gate failed (the
failures are printed, one line each).
"""

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

SCRIPT = Path(__file__).resolve()
REPO_ROOT = SCRIPT.parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"
UV_LOCK = REPO_ROOT / "uv.lock"
PKG_ROOT = REPO_ROOT / "src" / "msks" / "msks"

# The client tree the bundle freezes: the client package (the CLI,
# the TUI, and the GUI all live under it), the spec vocabulary, and
# the layering allowlist's shared leaves (test_layering.py's
# CLIENT_ALLOWED, minus client itself).
CLIENT_SUBTREES = ("client", "spec")
CLIENT_LEAVES = (
    "agecrypto",
    "configio",
    "conformance_args",
    "identity",
)

# Import names whose distribution name differs.
IMPORT_TO_DIST = {
    "PySide6": "pyside6-essentials",
    "yaml": "pyyaml",
}

# Group entries the tree never imports by name, each with its
# reason — the "config matches code" rule applied to the group.
JUSTIFIED_UNIMPORTED = {
    # The GUI binding dlopens libghostty through ctypes: the wheel
    # ships the library, no Python import ever names it.
    "pyghostty",
    # httpx's fallback CA bundle (the client pins the daemon's CA
    # through MSKSC_CAFILE, but the trust-store floor belongs to
    # the client's TLS surface too, so the group carries it).
    "certifi",
}


# The names the daemon alone imports — the base dependencies the
# bundle leaves out. A client import of any of these is the bug
# the import gate exists to catch.
def requirement_name(requirement: str) -> str:
    """The distribution name a requirement string declares."""
    match = re.match(r"\s*([A-Za-z0-9._-]+)", requirement)
    assert match is not None, f"unreadable requirement: {requirement!r}"
    return match.group(1).lower()


def daemon_only_names() -> frozenset[str]:
    """The names the daemon alone imports: what the base
    dependencies declare and the client group does not.

    Derived, not listed: a new daemon-only base dependency is
    blocked the day it lands, and a name that moves into the
    group stops being blocked — the blocklist and the two
    declarations can never disagree. A client import of any of
    these is the bug the import gate exists to catch (#1451).
    """
    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    base = {requirement_name(r) for r in data["project"]["dependencies"]}
    return frozenset(base - set(client_group_names()))


def client_tree_paths() -> list[Path]:
    """Every Python file in the client tree, sorted by module name."""
    paths = [PKG_ROOT / f"{leaf}.py" for leaf in CLIENT_LEAVES]
    for subtree in CLIENT_SUBTREES:
        paths.extend((PKG_ROOT / subtree).rglob("*.py"))
    return sorted(paths, key=lambda p: p.relative_to(PKG_ROOT).as_posix())


def module_name(path: Path) -> str:
    rel = path.relative_to(PKG_ROOT).with_suffix("").parts
    return "msks." + ".".join(rel)


def from_statement_names(node: ast.ImportFrom) -> list[str]:
    """The names a from-import declares; relative imports (level
    nonzero) stay inside msks and return empty."""
    if node.level or not node.module:
        return []
    return [node.module]


def node_import_names(node: ast.AST) -> list[str]:
    """The absolute-import names one import statement declares."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return from_statement_names(node)
    return []


def file_import_names(path: Path) -> list[str]:
    """The absolute-import names one file declares."""
    names = []
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in ast.walk(tree):
        names.extend(node_import_names(node))
    return names


def third_party_imports() -> dict[str, set[Path]]:
    """The third-party top-level imports of the client tree, by
    distribution name, with the files that import each."""
    found: dict[str, set[Path]] = {}
    for path in client_tree_paths():
        for name in file_import_names(path):
            top = name.split(".")[0]
            if top == "msks" or top in sys.stdlib_module_names:
                continue
            dist = IMPORT_TO_DIST.get(top, top).lower()
            found.setdefault(dist, set()).add(path)
    return found


def client_group_names() -> list[str]:
    """The distribution names declared in the client group."""
    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    requirements = data["dependency-groups"]["client"]
    return [requirement_name(req) for req in requirements]


def declared_gate_problems() -> list[str]:
    """The declared gate's failures, one line each."""
    declared = set(client_group_names())
    imported = third_party_imports()
    problems = []
    for dist in sorted(set(imported) - declared):
        files = ", ".join(
            str(p.relative_to(REPO_ROOT)) for p in sorted(imported[dist])
        )
        problems.append(
            f"{dist} is imported by the client tree ({files}) but is"
            " not a client dependency-group entry — the macOS bundle"
            " installs only the group (#1451)"
        )
    unused = declared - set(imported) - JUSTIFIED_UNIMPORTED
    if unused:
        problems.append(
            "group entries nothing in the client tree imports:"
            f" {sorted(unused)} — prune them, or extend"
            " JUSTIFIED_UNIMPORTED in scripts/check_client_deps.py"
            " with the reason"
        )
    stale = JUSTIFIED_UNIMPORTED - declared
    if stale:
        problems.append(
            "JUSTIFIED_UNIMPORTED entries missing from the group:"
            f" {sorted(stale)} — the justification and the group"
            " disagree"
        )
    return problems


# The import-walk driver, run as a fresh interpreter: install the
# daemon-only blockers, import every module in the client tree, and
# report failures on stdout (exit status carries the verdict). It
# loads this script by path for the shared constants, so it runs
# wherever the script does — including a venv holding only the
# client group.
DRIVER = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location(
    "check_client_deps", sys.argv[1]
)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["check_client_deps"] = mod
spec.loader.exec_module(mod)


class DaemonOnlyBlocker:
    \"\"\"Refuse the daemon-only imports (#1451).

    A meta-path finder that raises, rather than returning None:
    returning None falls through to the real finders and the import
    succeeds. Raised from find_spec, the message surfaces verbatim
    in the failing import's traceback.
    \"\"\"

    def __init__(self, blocked):
        self.blocked = blocked

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".")[0]
        if top in self.blocked:
            raise ImportError(
                f"{fullname}: daemon-only dependency — the client"
                " tree must not import it (#1451)"
            )
        return None


blocked = mod.daemon_only_names()
sys.meta_path.insert(0, DaemonOnlyBlocker(blocked))

# Root causes are computed BEFORE the walk: a module whose own
# file declares a daemon-only import. Computing them inside the
# failure handler would parse the failing file again — a syntax
# error would then raise inside the handler and kill the walk
# mid-report, losing every failure collected so far. The progress
# line is flushed per module, so a timeout's partial output ends
# on the module whose import hung.
roots = {
    mod.module_name(path)
    for path in mod.client_tree_paths()
    if any(
        n.split(".")[0] in blocked
        for n in mod.file_import_names(path)
    )
}
failures = []
for path in mod.client_tree_paths():
    name = mod.module_name(path)
    print(f"import {name}", flush=True)
    try:
        __import__(name)
    except Exception as exc:  # report, then fail below
        failures.append(f"{name}: {type(exc).__name__}: {exc}")

for name in sorted(roots & {f.split(":")[0] for f in failures}):
    print(f"FAIL (root cause) {name}")
for line in failures:
    print(f"FAIL {line}")
count = len(roots & {f.split(":")[0] for f in failures})
print(
    f"imported {len(mod.client_tree_paths())} modules,"
    f" {len(failures)} failures"
    f" ({count} root cause{'s' if count != 1 else ''})"
)
sys.exit(1 if failures else 0)
"""


def import_gate_problems() -> list[str]:
    """The import gate's failures, one line each (empty when the
    walk passes)."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", DRIVER, str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=REPO_ROOT,
        )
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout if isinstance(exc.stdout, str) else ""
        tail = partial.splitlines()[-3:]
        return [
            "client-tree import walk timed out after 120s (#1451)"
            " — the module whose import hung is the last line:"
            "",
            *tail,
        ]
    if result.returncode == 0:
        return []
    return [
        "client-tree import walk failed (#1451):",
        *result.stdout.splitlines(),
        *result.stderr.splitlines(),
    ]


def lock_packages() -> dict[str, list[dict]]:
    """The lock's packages, indexed by name (one entry per
    resolution-marker variant)."""
    with UV_LOCK.open("rb") as fh:
        lock = tomllib.load(fh)
    packages: dict[str, list[dict]] = {}
    for entry in lock["package"]:
        packages.setdefault(entry["name"], []).append(entry)
    return packages


def wheel_platform(url: str) -> str:
    """The platform tag of a wheel URL's basename."""
    basename = url.rsplit("/", 1)[-1]
    return basename[:-4].rsplit("-", 1)[-1]


def mac_compatible(platform: str) -> bool:
    """True when a wheel's platform tag installs on macOS arm64
    as-is: pure (``any``), or an arm64/universal2 build."""
    if platform == "any":
        return True
    return platform.startswith("macosx") and platform.endswith(
        ("arm64", "universal2")
    )


def mac_wheel_presents(entries: list[dict]) -> bool:
    """True when any locked variant of the package ships a wheel
    the macOS arm64 bundle installs as-is."""
    for entry in entries:
        for wheel in entry.get("wheels", []):
            if mac_compatible(wheel_platform(wheel["url"])):
                return True
    return False


def lock_client_group(packages: dict[str, list[dict]]) -> list[str]:
    """The client group's names as the lock resolved them."""
    msks_entry = next(p for p in packages["msks"])
    return sorted(
        dep["name"] for dep in msks_entry["dev-dependencies"]["client"]
    )


def client_closure(
    packages: dict[str, list[dict]], group: list[str]
) -> set[str]:
    """Every package the group's resolution reaches, following
    each package's locked dependencies across variants."""
    closure: set[str] = set()
    queue = list(group)
    while queue:
        name = queue.pop(0)
        if name in closure:
            continue
        closure.add(name)
        for entry in packages[name]:
            for dep in entry.get("dependencies", []):
                queue.append(dep["name"])
    return closure


def wheel_gate_problems() -> list[str]:
    """The wheel gate's failures, one line each."""
    packages = lock_packages()

    # The lock's client group must match pyproject's exactly — a
    # drift means uv lock was not run after the group changed.
    try:
        locked_group = lock_client_group(packages)
    except KeyError:
        return [
            "uv.lock holds no client-group resolution (#1451) — run uv lock"
        ]
    if locked_group != sorted(client_group_names()):
        return [
            "uv.lock's client group does not match pyproject's"
            " (#1451) — run uv lock"
        ]
    return missing_wheel_problems(packages, locked_group)


def missing_wheel_problems(
    packages: dict[str, list[dict]], locked_group: list[str]
) -> list[str]:
    """The closure's packages that lack a macOS arm64 wheel at
    the locked version, one line each."""
    closure = client_closure(packages, locked_group)
    missing = [
        name
        for name in sorted(closure)
        if not mac_wheel_presents(packages[name])
    ]
    if not missing:
        return []
    return [
        "client-group packages with no pure or macOS arm64/universal2"
        f" wheel at the locked version (#1451): {missing} — the"
        " bundle's subset install would build from source; drop the"
        " package from the client path or build it on the runner"
    ]


def main() -> int:
    gates = (
        ("declared", declared_gate_problems),
        ("import", import_gate_problems),
        ("wheel", wheel_gate_problems),
    )
    failed = False
    for name, gate in gates:
        problems = gate()
        if problems:
            failed = True
            print(f"[client-deps] {name} gate failed:")
            for line in problems:
                print(f"  {line}")
        else:
            print(f"[client-deps] {name} gate ok")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
