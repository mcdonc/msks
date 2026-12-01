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
TEXTUAL_PKG = REPO_ROOT / "nix" / "textual-pkg.nix"
LITELLM_PKG = REPO_ROOT / "nix" / "litellm-pkg.nix"
CERTIFI_PKG = REPO_ROOT / "nix" / "certifi-pkg.nix"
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
    the GUI names are stripped per the lean-closure stance,
    #1023)."""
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
    """pythonRemoveDeps is pinned to the names the lean-closure
    stance covers (#1023): uvicorn re-served plain, and the two
    GUI names the pip surface owns. The names are lower case
    because the hook's sed matches the METADATA exactly and
    hatchling normalizes dependency names there — the pinned
    set fails the moment a mixed-case entry slips in. A new
    removal is a deliberate decision — this test is where it
    gets recorded."""
    assert nix_removed_dependency_names() == {
        "uvicorn",
        "pyside6-essentials",
        "pyghostty",
    }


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


def test_the_certifi_overlay_and_gate_stay_wired() -> None:
    """flake.nix and devenv.nix compose both halves
    of the conditional certifi overlay (#785): the overlay itself,
    the floor its condition reads, and the eval-time gate. Dropping
    any of those lines while a supported pin sits below the floor
    fails deep in the build's runtime-deps check — this test fails
    at pytest time instead, naming the file. The greps run over
    comment-stripped lines, so a commented-out line counts as
    dropped. The module left the composition list with #1289: its
    default package is the flake's pinned build, and the module's
    own contract is the test below."""
    for path, prefix in COMPOSITIONS.items():
        stripped = strip_comments((REPO_ROOT / path).read_text())
        overlay = f"{prefix}certifi-overlay.nix"
        gate = f"{prefix}certifi-gate.nix"
        floor = f"{prefix}certifi-floor.nix"
        assert overlay in stripped, (
            f"{path} dropped the certifi overlay ({overlay}) — a pin "
            f"below the pyproject floor fails the build's runtime "
            f"deps check without it (#785)"
        )
        assert gate in stripped, (
            f"{path} dropped the certifi gate ({gate}) — a composed "
            f"set below the floor loses its named eval-time check "
            f"(#785)"
        )
        assert floor in stripped, (
            f"{path} dropped the floor read ({floor}) — the overlay "
            f"condition and the gate lose the one pyproject floor "
            f"definition (#785)"
        )


def test_the_module_composes_no_python() -> None:
    """nix/module.nix runs the flake's pinned build and composes no
    python of its own (#1289): no python package set, no certifi
    composition, no vendored pins. A regression that rebuilds the
    module's default against the host's nixpkgs drags that machinery
    back with it — this test fails at pytest time instead, naming
    what came back. The greps run over comment-stripped lines."""
    stripped = strip_comments((REPO_ROOT / "nix/module.nix").read_text())
    for came_back in (
        "python314",
        "import ./certifi",
        "textual-pkg.nix",
        "litellm-pkg.nix",
    ):
        assert came_back not in stripped, (
            f"nix/module.nix composes {came_back!r} again — the "
            "module's default package is the flake's pinned build, "
            "and a host that wants its own composition sets "
            "services.msksd.package (#1289)"
        )


def assert_hand_pinned_floor_covers_pyproject(
    pkg_nix: Path, name: str, stake: str, bump_hint: str
) -> None:
    """The hand-pinned wheel a *-pkg.nix file builds satisfies
    pyproject's >= floor for *name*: the runtime check refuses a
    build whose pin sits below the floor, and the pin is the only
    nix-side version guarantee for a dependency built by hand."""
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


def test_the_hand_pinned_textual_floor_covers_pyproject() -> None:
    """pyproject's textual floor stays within what textual-pkg.nix
    pins. textual is a dependency this repo builds by hand from an
    exact wheel, so a floor bump in pyproject that the nix pin
    misses cannot fail the runtime check (8.2.9 required, 8.2.8
    shipped) and no smoke covers the TUI focus semantics the floor
    exists for — this test is that net."""
    assert_hand_pinned_floor_covers_pyproject(
        TEXTUAL_PKG,
        "textual",
        "the TUI focus semantics the floor exists for",
        "bump the pin per the file's bump-workflow header (wheel "
        "URL, hash, and propagatedBuildInputs from the new wheel's "
        "METADATA)",
    )


def test_the_hand_pinned_certifi_floor_covers_pyproject() -> None:
    """pyproject's certifi floor stays within what certifi-pkg.nix
    pins (#606). The overlay applies that wheel only while a set's
    own certifi sits below the floor (#785) — the NixOS module's
    composition still can, on a host nixpkgs below it — and the
    root-store refreshes the floor names (the emSign root removals)
    are exactly what a stale pin would silently drop: the nix-built
    daemon would keep verifying upstream TLS against roots the
    floor retired."""
    assert_hand_pinned_floor_covers_pyproject(
        CERTIFI_PKG,
        "certifi",
        "the root-store refreshes the floor names",
        "bump the pin (wheel URL and hash from the new uv.lock entry)",
    )


def test_the_hand_pinned_litellm_floor_covers_pyproject() -> None:
    """pyproject's litellm floor stays within what litellm-pkg.nix
    pins (#607). The hand pin ships the exact wheel uv.lock vets —
    the pinned channel's own litellm sits below it — and the miss
    fails only the msks package's runtime check at nix build time;
    this test fails at pytest time instead, naming the pin to
    bump."""
    assert_hand_pinned_floor_covers_pyproject(
        LITELLM_PKG,
        "litellm",
        "the >=1.110.2 Router semantics llm.py was reviewed against",
        "bump the pin per the file's bump-workflow header (wheel "
        "URL, hash, and propagatedBuildInputs from the new wheel's "
        "METADATA)",
    )
