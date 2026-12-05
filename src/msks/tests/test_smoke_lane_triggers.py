"""The CI lanes' path triggers name their tests-tree closure (#1364).

Every lane here runs ``python -m pytest`` against files under
``src/msks/tests``, and the run reads tests-tree modules before its
first test: the ``conftest.py`` of every ancestor directory (the
tests-tree conftest imports ``guestassets`` and presets the smoke
``TEST_*`` defaults), the ``__init__.py`` of every ancestor package,
and every tests-tree module a collected file imports — the console
smoke imports ``testkeys``, and the egress conformance test imports
the core conformance module it shares a helper with. A path filter
that omits one of them skips the lane on a change to exactly that
module: the #1364 shape, where a ``guestassets.py``-only change
skipped every smoke lane while the unfiltered unit job stayed green
and the guestassets-derived defaults went untested.

The guard computes each lane's closure from the tree itself — the
pytest paths the lane's jobs actually name — and fails naming every
file neither the push nor the pull_request block lists, so a new
tests-tree import a lane reads fails here, not as a quietly skipped
CI lane. The closure is a deliberate superset of what one lane's
run executes: a module any collected file imports counts, wherever
the import sits, so an import only a deselected test reads still
re-runs the lane — the conservative direction. The macOS and nix
workflows stay out on purpose: their filters are opt-ins (the
client surfaces, the flake), not a claim to cover the suite they
run.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
TESTS_DIR = REPO_ROOT / "src" / "msks" / "tests"

#: The lanes whose path filters claim to cover the pytest run they
#: gate: the four real-VM smoke lanes, and the guest-assets lane,
#: whose ``-k real_built`` import pinning is the only CI run of the
#: real-image tests.
LANES = (
    "smoke-debian",
    "smoke-egress",
    "smoke-fedora",
    "smoke-nixos",
    "guest-assets",
)

#: One tests-tree path a step's run command names.
PYTEST_PATH = re.compile(r"src/msks/tests/[\w./-]+")

#: The lane files whose built-guest cache key each guest-assets
#: matrix leg claims byte-identically (the club the lanes' own
#: comments document).
GUEST_KEY_TWINS = {
    "debian": ("smoke-debian", "smoke-egress"),
    "nixos": ("smoke-nixos",),
    "fedora": ("smoke-fedora",),
}


def test_each_lane_names_its_tests_tree_closure() -> None:
    """Every tests-tree file a lane's pytest run reads — the entry
    files its jobs name, the conftests and package inits above
    them, and the tree modules those import — is a path both
    trigger blocks list. A lane whose commands name no tests-tree
    path fails at once: an extraction miss would otherwise grade
    an empty closure and pass having verified nothing."""
    # read_at_import walks ancestors only up to the tests tree;
    # pytest (confcutdir at the repo root) would also read any
    # conftest above it, and a package __init__ above it changes
    # the module names pytest gives the collected files — both are
    # read before the first test, so the guard pins that neither
    # stands there. The day one appears this fails and the walk
    # must grow to match.
    for directory in TESTS_DIR.parents:
        for name in ("conftest.py", "__init__.py"):
            assert not (directory / name).is_file(), (
                f"{name} above the tests tree ({directory}) is read "
                "by every lane the guard grades; extend read_at_import"
            )
        if directory == REPO_ROOT:
            break
    for lane in LANES:
        workflow = load_workflow(lane)
        pytest_paths = lane_pytest_paths(workflow)
        assert pytest_paths, (
            f"{lane}: no src/msks/tests path in any run command"
        )
        push = trigger_paths(workflow, "push")
        pull = trigger_paths(workflow, "pull_request")
        for path in sorted(lane_closure(workflow)):
            listed_path = path.relative_to(REPO_ROOT).as_posix()
            assert listed(listed_path, push), (
                f"{lane}: the push triggers omit {listed_path}"
            )
            assert listed(listed_path, pull), (
                f"{lane}: the pull_request triggers omit {listed_path}"
            )


def test_guest_assets_legs_hash_the_lanes_keys_identically() -> None:
    """Each guest-assets matrix leg's restore key, its matrix values
    substituted, equals the key every guest-cache step in the
    matching lanes hashes, and the restored path equals theirs —
    for the x86_64 legs (#1366) and the arm64 ones (#1367) alike;
    the arch segment is what keeps the two entry sets apart. The
    equality is an ordered protocol across five files no compiler
    sees: the key prefix, the runner.arch segment, and the
    hashFiles argument order and membership must all match, or the
    keys fork and the repo caches two guest builds per input set
    where one would serve. Quoting and spacing normalize away (a
    matrix value and a quoted literal hash the same file); the
    order and the file list do not. The leg's closing-grep test
    name must name a real test in test_imagestore.py, or the grep
    goes inert and the quietly-skipped guard it exists for holds
    nothing."""
    imagestore = (TESTS_DIR / "test_imagestore.py").read_text()
    for job_name in ("build-guest", "build-guest-arm64"):
        legs = load_workflow("guest-assets")["jobs"][job_name]["strategy"][
            "matrix"
        ]["include"]
        assert {leg["flavor"] for leg in legs} == set(GUEST_KEY_TWINS), (
            job_name
        )
        restores = [
            step
            for step in load_workflow("guest-assets")["jobs"][job_name][
                "steps"
            ]
            if str(step.get("uses", "")).startswith("actions/cache")
        ]
        assert len(restores) == 1, job_name
        for leg in legs:
            assert f"def {leg['test']}(" in imagestore, leg["test"]
            substituted = restores[0]["with"]["key"]
            for field in ("flavor_nix_2", "flavor_nix", "guest_dir", "flavor"):
                substituted = substituted.replace(
                    "${{ matrix." + field + " }}", leg[field]
                ).replace("matrix." + field, leg[field])
            restored_path = restores[0]["with"]["path"].replace(
                "${{ matrix.guest_dir }}", leg["guest_dir"]
            )
            assert "matrix." not in substituted, substituted
            for lane in GUEST_KEY_TWINS[leg["flavor"]]:
                caches = [
                    step
                    for job in load_workflow(lane)["jobs"].values()
                    for step in job["steps"]
                    if str(step.get("uses", "")).startswith("actions/cache")
                    and ".devenv/state/guest"
                    in str(step.get("with", {}).get("path", ""))
                ]
                assert caches, f"{lane}: no guest-dir cache step to compare"
                for step in caches:
                    assert normalized(step["with"]["key"]) == normalized(
                        substituted
                    ), (
                        f"{lane}: the {job_name} {leg['flavor']} leg's key "
                        "diverged from the lane's"
                    )
                    assert step["with"]["path"] == restored_path, (
                        f"{lane}: the {job_name} {leg['flavor']} leg restores "
                        "a different guest dir than the lane caches"
                    )


def test_the_closure_machinery_reads_imports_and_globs() -> None:
    """The helpers the guard runs on, exercised where the tree
    itself never reaches them: a relative ``from .`` resolves
    against the file's own package (no file in the tree uses one
    today), and the filter matcher keeps ``*`` inside one directory
    while ``**`` spans them — the GitHub path-filter semantics the
    trigger lists rely on. A pattern that outlives the path, or a
    path no listed pattern covers, answers no."""
    statement = ast.parse("from . import helpers\n").body[0]
    assert isinstance(statement, ast.ImportFrom)
    assert from_names(statement, ["test_smoke", "core"]) == [
        "test_smoke.core.helpers"
    ]
    statement = ast.parse("from ..conftest import a, b\n").body[0]
    assert isinstance(statement, ast.ImportFrom)
    assert from_names(statement, ["test_smoke", "egress"]) == [
        "test_smoke.conftest",
        "test_smoke.conftest.a",
        "test_smoke.conftest.b",
    ]
    assert listed("a/b.py", ["a/*.py"])
    assert not listed("a/b/c.py", ["a/*.py"])
    assert listed("a/b/c.py", ["a/**"])
    assert listed("a", ["**"])
    assert not listed("a", ["a/b"])
    assert not listed("a/b", ["a"])
    assert not listed("a", ["**/b"])


def load_workflow(lane: str) -> dict:
    """One lane's workflow document, parsed."""
    return yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / f"{lane}.yml").read_text()
    )


def normalized(key: str) -> str:
    """A cache key with quoting and spacing removed: the comparison
    is over the argument order and membership, not the spelling of
    each argument."""
    return key.replace("'", "").replace(" ", "")


def trigger_paths(workflow: dict, event: str) -> list[str]:
    """One trigger block's path filter. pyyaml speaks YAML 1.1,
    which reads the bare ``on:`` key as the boolean True; the
    parse here leans on that quirk."""
    return workflow[True][event]["paths"]


def lane_closure(workflow: dict) -> set[Path]:
    """Every tests-tree file the lane's pytest run reads before its
    first test: the entry files (a directory argument expands to
    everything pytest collects under it), each entry's ancestor
    conftests and package inits, and the closure of the tests-tree
    modules those import."""
    files: set[Path] = set()
    frontier: list[Path] = []
    for argument in lane_pytest_paths(workflow):
        for entry in collected(REPO_ROOT / argument):
            for path in read_at_import(entry):
                if path not in files:
                    files.add(path)
                    frontier.append(path)
    while frontier:
        for name in imported_names(frontier.pop()):
            for module in resolve(name):
                if module not in files:
                    files.add(module)
                    frontier.append(module)
    return files


def lane_pytest_paths(workflow: dict) -> list[str]:
    """The tests-tree paths the lane's steps pass to pytest, one
    per run command; comment lines inside a script stay out, so a
    comment naming a path never counts as a run of it."""
    found: list[str] = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            for line in step.get("run", "").splitlines():
                if not line.lstrip().startswith("#"):
                    found += PYTEST_PATH.findall(line)
    return sorted(set(found))


def collected(target: Path) -> list[Path]:
    """The files one pytest argument collects: a directory
    argument's whole tree, a file argument itself."""
    if target.is_dir():
        return sorted(target.rglob("*.py"))
    return [target]


def read_at_import(path: Path) -> set[Path]:
    """The file itself plus what loading it reads: the conftest of
    every ancestor directory (pytest loads them all up to the repo
    root; none live above the tests tree today) and the
    ``__init__.py`` of every ancestor package."""
    files = {path}
    directory = path.parent
    while True:
        for name in ("conftest.py", "__init__.py"):
            if (directory / name).is_file():
                files.add(directory / name)
        if directory == TESTS_DIR:
            return files
        directory = directory.parent


def imported_names(path: Path) -> list[str]:
    """The dotted module names a file imports, translated into the
    tests tree's top-level namespace: ``from test_smoke import x``
    reads ``test_smoke`` (and a submodule x when the tree has one),
    and a relative import resolves against the file's own
    package."""
    tree = ast.parse(path.read_text())
    package = package_of(path)
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += from_names(node, package)
    return names


def package_of(path: Path) -> list[str]:
    """The file's package, from the tests tree down: ``['test_smoke',
    'core']`` for a core test, ``[]`` at the tree root."""
    parts: list[str] = []
    for parent in path.parents:
        if parent == TESTS_DIR:
            break
        parts.append(parent.name)
    parts.reverse()
    return parts


def from_names(node: ast.ImportFrom, package: list[str]) -> list[str]:
    """One ``from ... import`` statement's module candidates: the
    module itself plus each imported name as a submodule (an
    attribute import resolves to nothing in the tree, a submodule
    import to its file), with relative levels resolved first."""
    if node.level:
        base = package[: len(package) - (node.level - 1)]
    else:
        base = []
    module = node.module.split(".") if node.module else []
    names = [".".join([*base, *module])] if module else []
    for alias in node.names:
        names.append(".".join([*base, *module, alias.name]))
    return names


def resolve(name: str) -> list[Path]:
    """The tests-tree files a dotted import reads: the package
    ``__init__.py`` or module file for the name and for every
    package prefix — importing ``test_smoke.core.test_x`` reads
    both ``__init__.py`` files on the way down, and a name that is
    both a package and a module resolves to the package, the way
    Python's importer picks. A name that resolves nowhere in the
    tree (stdlib, third-party, ``msks``) reads nothing."""
    files: list[Path] = []
    parts = name.split(".")
    for depth in range(1, len(parts) + 1):
        relative = Path(*parts[:depth])
        for module in (
            TESTS_DIR / relative / "__init__.py",
            TESTS_DIR / f"{relative}.py",
        ):
            if module.is_file():
                files.append(module)
                break
    return files


def listed(path: str, patterns: list[str]) -> bool:
    """Whether one trigger block's filter covers *path*, under the
    GitHub path-filter semantics: ``*`` matches inside one
    directory segment, ``**`` matches any number of segments."""
    segments = path.split("/")
    return any(
        glob_match(pattern.split("/"), segments) for pattern in patterns
    )


def glob_match(pattern: list[str], segments: list[str]) -> bool:
    if not pattern:
        return not segments
    if pattern[0] == "**":
        return any(
            glob_match(pattern[1:], segments[skip:])
            for skip in range(len(segments) + 1)
        )
    return (
        bool(segments)
        and fnmatch.fnmatchcase(segments[0], pattern[0])
        and glob_match(pattern[1:], segments[1:])
    )
