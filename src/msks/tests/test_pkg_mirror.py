"""Guards over the msks wheel build's nix mirror (#203).

`nix/msks-pkg.nix` hand-mirrors `[project.dependencies]`; when #196
added textual the mirror drifted and the failure surfaced only at
package build time (the pythonRuntimeDepsCheckHook refuses the
wheel). These checks compare the two lists by name so the next
dependency addition fails a test instead of a build.

The client tree has no nix mirror of its own (#793): the client
package is gone with the client output, and test_layering.py's
static import allowlist holds the client to its siblings,
stdlib, third-party packages, and the shared leaves.
"""

import json
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PYPROJECT = REPO_ROOT / "pyproject.toml"
PKG_NIX = REPO_ROOT / "nix" / "msks-pkg.nix"
LITELLM_PKG = REPO_ROOT / "nix" / "litellm-pkg.nix"
PYSIDE6_PKG = REPO_ROOT / "nix" / "pyside6-essentials-pkg.nix"
SHIBOKEN6_PKG = REPO_ROOT / "nix" / "shiboken6-pkg.nix"
PYGHOSTTY_PKG = REPO_ROOT / "nix" / "pyghostty-pkg.nix"
DEVENV_LOCK = REPO_ROOT / "devenv.lock"
FLAKE_LOCK = REPO_ROOT / "flake.lock"


def strip_comments(block: str) -> str:
    """Drop `# …` tails so a bracket or name inside a comment cannot
    confuse the parses below."""
    return "\n".join(line.split("#", 1)[0] for line in block.splitlines())


def dependency_names() -> set[str]:
    deps = tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]
    return {re.split(r"[><=~!;\[]", d)[0].strip().lower() for d in deps}


def version_tuple(text: str) -> tuple[int, ...]:
    """`"8.2.8"` → `(8, 2, 8)`: numeric compare, so `8.2.10` sorts
    above `8.2.9` where the strings compare below it."""
    return tuple(int(part) for part in text.split("."))


def nix_dependency_block(nix_path: Path) -> str:
    """The lines of a package file's dependencies list, sans brackets."""
    nix = strip_comments(nix_path.read_text())
    start = nix.index("dependencies = [")
    body = nix[start + len("dependencies = [") : nix.index("]", start)]
    return body


def nix_dependency_names(nix_path: Path) -> set[str]:
    """The dependency names a package file's nix list carries."""
    return {
        line.strip()
        for line in nix_dependency_block(nix_path).splitlines()
        if line.strip()
    }


def nix_removed_dependency_names() -> set[str]:
    """The names msks-pkg.nix's ``pythonRemoveDeps`` strips from
    the wheel metadata at build time: the mirror tests subtract
    them, so a stripped name is a deliberate, visible decision
    rather than silent drift.

    The entries are kept verbatim, mixed case included: the
    remove hook's sed matches the wheel METADATA case-
    sensitively and hatchling normalizes dependency names to
    lower case there, so a mixed-case entry strips nothing —
    and shows up here as a name the mirror cannot match."""
    nix = strip_comments(PKG_NIX.read_text())
    start = nix.index("pythonRemoveDeps = [")
    body = nix[start + len("pythonRemoveDeps = [") : nix.index("]", start)]
    return {
        line.strip().strip('"') for line in body.splitlines() if line.strip()
    }


def mirrored_dependency_names() -> set[str]:
    """The dependency names the nix package actually carries:
    pyproject's set minus the removals (uvicorn's bracketed line
    is dropped and re-served by the plain nixpkgs package, and
    the GUI names come from their own wheel files since #1325)."""
    return dependency_names() - nix_removed_dependency_names()


def test_every_pyproject_dependency_is_in_the_nix_package() -> None:
    """Each [project.dependencies] name appears in msks-pkg.nix's
    dependencies list — the mirror the package closure builds
    from — unless pythonRemoveDeps names it."""
    have = nix_dependency_names(PKG_NIX)
    missing = mirrored_dependency_names() - have
    assert not missing, (
        f"pyproject dependencies missing from nix/msks-pkg.nix: "
        f"{sorted(missing)} — the package build fails its runtime "
        f"deps check without them (#203)"
    )


def test_no_extra_nix_dependencies_beyond_pyproject() -> None:
    """The nix list carries nothing pyproject does not name, so the
    mirror stays a mirror and the two cannot drift apart silently."""
    have = nix_dependency_names(PKG_NIX)
    extra = have - dependency_names()
    assert not extra, (
        f"nix/msks-pkg.nix dependencies pyproject does not declare: "
        f"{sorted(extra)}"
    )


def test_the_removal_list_carries_only_the_known_names() -> None:
    """pythonRemoveDeps is pinned to the one name the mirror
    cannot serve directly (#1023, #1325): uvicorn's bracketed
    line, re-served by the plain nixpkgs package. The GUI names
    left the list when their wheels entered the closure
    (#1325), and a new removal is a deliberate decision — this
    test is where it gets recorded. The entry is lower case
    because the hook's sed matches the METADATA exactly and
    hatchling normalizes dependency names there."""
    assert nix_removed_dependency_names() == {"uvicorn"}


def test_both_locks_pin_the_same_nixpkgs_revision() -> None:
    """docs/development.md's and flake.nix's claim that each flake
    attribute builds the same store path as its `devenv build
    outputs.<name>` twin holds while both locks pin the same nixpkgs
    revision (#537). devenv.yaml tracks the moving nixpkgs-unstable
    branch and the flake pins a rev, so a devenv bump that leaves
    flake.lock behind fails here — re-pin the flake to match, or
    soften the same-path claim where it is stated
    (docs/development.md, flake.nix)."""

    def locked_rev(path: Path) -> str:
        nodes = json.loads(path.read_text())["nodes"]
        return nodes["nixpkgs"]["locked"]["rev"]

    devenv_rev = locked_rev(DEVENV_LOCK)
    flake_rev = locked_rev(FLAKE_LOCK)
    assert devenv_rev == flake_rev, (
        f"devenv.lock pins nixpkgs {devenv_rev[:12]} but flake.lock "
        f"pins {flake_rev[:12]} — the flake and devenv outputs no "
        f"longer build the same store paths; re-pin one to match "
        f"the other or update the same-path claim (#537)"
    )


COMPOSITIONS = {
    "flake.nix": "./nix/",
    "devenv.nix": "./nix/",
}


def test_the_floor_tripwire_stays_wired() -> None:
    """flake.nix and devenv.nix — the two compositions that build
    the wheel — apply nix/certifi-floor.nix's tripwire (#785, #1290):
    the pinned set clears the floor, and a future pin
    below a raised floor aborts at eval time instead of failing
    deep in the build's runtime-deps check. Dropping the tripwire
    while the pin sits above the floor is silent today — this test
    fails at pytest time instead, naming the file. The greps run
    over comment-stripped lines, so a commented-out line counts as
    dropped."""
    for path, prefix in COMPOSITIONS.items():
        stripped = strip_comments((REPO_ROOT / path).read_text())
        floor = f"{prefix}certifi-floor.nix"
        assert floor in stripped, (
            f"{path} dropped the certifi floor tripwire ({floor}) — "
            f"a pin below the floor fails the build's runtime deps "
            f"check without it (#785, #1290)"
        )
        assert "asserted" in stripped, (
            f"{path} reads the floor but applies no tripwire — the "
            f"set must pass through certifi-floor.nix's `asserted` "
            f"or a below-floor pin is silent (#1290)"
        )


def test_the_retired_machinery_stays_retired() -> None:
    """The certifi overlay, the pinned wheel, the eval gate, and the
    vendored textual pin are gone (#1290, #1296): the
    pinned set carries a certifi and a textual exactly at the
    floors pyproject declares, so the machinery that patched a
    below-floor pin builds nothing. A re-introduction means a pin
    or a floor moved without this test's say-so — it fails at
    pytest time, naming the file that composed the retired piece."""
    subjects = [
        REPO_ROOT / "flake.nix",
        REPO_ROOT / "devenv.nix",
        *sorted((REPO_ROOT / "nix").glob("*.nix")),
        *sorted((REPO_ROOT / "nix" / "tests").glob("*.nix")),
        *sorted((REPO_ROOT / "nix" / "module").glob("*.nix")),
    ]
    retired = (
        "certifi-overlay.nix",
        "certifi-pkg.nix",
        "certifi-gate.nix",
        "textual-pkg.nix",
    )
    for path in subjects:
        stripped = strip_comments(path.read_text())
        for gone in retired:
            assert gone not in stripped, (
                f"{path} composes {gone} again — the pinned "
                "set clears the floors and the retired "
                "machinery builds nothing (#1290, #1296); reconcile "
                "the pin and the floors instead"
            )


def test_the_module_composes_no_python() -> None:
    """The module — the facade and every half it imports — runs
    the flake's pinned build and composes no python of its own
    (#1289): no python package set, no certifi composition, no
    vendored pins. A regression that rebuilds the module's default
    against the host's nixpkgs drags that machinery back with it —
    this test fails at pytest time instead, naming what came
    back. The greps run over comment-stripped lines."""
    module_files = [
        REPO_ROOT / "nix/module.nix",
        *sorted((REPO_ROOT / "nix/module").glob("*.nix")),
    ]
    for module_file in module_files:
        stripped = strip_comments(module_file.read_text())
        for came_back in (
            "python314",
            "import ./certifi",
            "import ../certifi",
            "textual-pkg.nix",
            "litellm-pkg.nix",
        ):
            assert came_back not in stripped, (
                f"{module_file.name} composes {came_back!r} again "
                "— the module's default package is the flake's "
                "pinned build, and a host that wants its own "
                "composition sets services.msksd.package (#1289)"
            )


def assert_hand_pinned_versions_cover_pyproject(
    pkg_nix: Path, name: str, stake: str, bump_hint: str
) -> None:
    """The hand-pinned wheel a *-pkg.nix file builds satisfies
    pyproject's specifier for *name*: the runtime check refuses
    a build whose pin sits outside it, and the pin is the only
    nix-side version guarantee for a dependency built by hand.
    The floor and the ceiling are checked apart: a pin above
    the ceiling passes the floor and fails only at nix build
    time."""
    specifier = next(
        d
        for d in tomllib.loads(PYPROJECT.read_text())["project"][
            "dependencies"
        ]
        if re.split(r"[><=~!;\[]", d)[0].strip().lower() == name
    )
    floor = re.search(r">=\s*(\d+(?:\.\d+)*)", specifier)
    assert floor is not None, (
        f"pyproject's {name} specifier {specifier!r} declares no "
        f">= floor for {pkg_nix.name} to cover"
    )
    pin = re.search(
        r'version = "([^"]+)"', strip_comments(pkg_nix.read_text())
    )
    assert pin is not None, f"{pkg_nix.name} lost its version pin"
    pin_v = version_tuple(pin.group(1))
    floor_v = version_tuple(floor.group(1))
    assert pin_v >= floor_v, (
        f"pyproject wants {name}>={floor.group(1)}; "
        f"nix/{pkg_nix.name} pins {pin.group(1)} — {bump_hint}, or "
        f"the closure runs on a {name} older than its declared "
        f"floor, past {stake}"
    )
    ceiling = re.search(r"<=?\s*(\d+(?:\.\d+)*)", specifier)
    if ceiling is not None:
        ceiling_v = version_tuple(ceiling.group(1))
        assert pin_v < ceiling_v, (
            f"pyproject wants {name}<{ceiling.group(1)}; "
            f"nix/{pkg_nix.name} pins {pin.group(1)} — {bump_hint}, "
            f"or the closure runs on a {name} newer than its "
            f"declared ceiling, past {stake}"
        )


def test_the_hand_pinned_litellm_versions_cover_pyproject() -> None:
    """pyproject's litellm specifier stays within what
    litellm-pkg.nix pins (#607). The hand pin ships the exact
    wheel uv.lock vets — the pinned channel's own litellm sits
    below it — and the miss fails only the msks package's
    runtime check at nix build time; this test fails at pytest
    time instead, naming the pin to bump."""
    assert_hand_pinned_versions_cover_pyproject(
        LITELLM_PKG,
        "litellm",
        "the >=1.110.2 Router semantics llm.py was reviewed against",
        "bump the pin per the file's bump-workflow header (wheel "
        "URL, hash, and propagatedBuildInputs from the new wheel's "
        "METADATA)",
    )


def test_the_hand_pinned_pyside6_versions_cover_pyproject() -> None:
    """pyproject's PySide6-Essentials specifier stays within
    what pyside6-essentials-pkg.nix pins (#1325). The hand pin
    ships the exact wheel pair uv.lock vets — the pinned
    channel's own pyside6 builds from Qt sources and carries a
    name the wheel's metadata never asks for — and the miss
    fails the msks package's runtime check at nix build time;
    this test fails at pytest time instead, naming the pin to
    bump."""
    assert_hand_pinned_versions_cover_pyproject(
        PYSIDE6_PKG,
        "pyside6-essentials",
        "the soname and plugin layout the devenv gui-libs set "
        "verified against",
        "bump the pin per the file's bump-workflow header (wheel "
        "URLs and hashes from uv.lock, then re-run the gui-libs "
        "soname verification a Qt minor can invalidate)",
    )


def pinned_version(pkg_nix: Path) -> str:
    """The version a *-pkg.nix file pins."""
    pin = re.search(
        r'version = "([^"]+)"', strip_comments(pkg_nix.read_text())
    )
    assert pin is not None, f"{pkg_nix.name} lost its version pin"
    return pin.group(1)


def test_the_shiboken6_pin_matches_the_pyside6_pair() -> None:
    """shiboken6-pkg.nix pins the same version
    pyside6-essentials-pkg.nix does (#1325): the PySide6 wheel
    requires the same shiboken6 version, and a pair that
    disagrees fails the pyside6 package's own runtime check at
    nix build time; this test fails at pytest time instead,
    naming the wheel that drifted."""
    assert pinned_version(SHIBOKEN6_PKG) == pinned_version(PYSIDE6_PKG), (
        "nix/shiboken6-pkg.nix pins "
        f"{pinned_version(SHIBOKEN6_PKG)} beside "
        f"nix/pyside6-essentials-pkg.nix's "
        f"{pinned_version(PYSIDE6_PKG)} — the PySide6 wheel "
        "requires the same shiboken6 version; bump the pair "
        "together from uv.lock"
    )


def test_the_hand_pinned_pyghostty_matches_pyproject() -> None:
    """pyproject pins pyghostty exactly (==, a dev snapshot), so
    the nix pin has no range to sit in: pyghostty-pkg.nix must
    pin the same version, or the msks package's runtime check
    refuses the build at nix build time; this test fails at
    pytest time instead, naming the pin that drifted."""
    specifier = next(
        d
        for d in tomllib.loads(PYPROJECT.read_text())["project"][
            "dependencies"
        ]
        if re.split(r"[><=~!;\[]", d)[0].strip().lower() == "pyghostty"
    )
    pin = re.search(r"==\s*(\S+)", specifier)
    assert pin is not None, (
        f"pyproject's pyghostty specifier {specifier!r} pins no "
        f"exact version for {PYGHOSTTY_PKG.name} to mirror"
    )
    assert pinned_version(PYGHOSTTY_PKG) == pin.group(1), (
        "nix/pyghostty-pkg.nix pins "
        f"{pinned_version(PYGHOSTTY_PKG)} beside pyproject's "
        f"{pin.group(1)} — a == pin admits no range; bump the "
        "wheel from uv.lock"
    )
