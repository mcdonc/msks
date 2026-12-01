# The one definition of the certifi floor (#785): pyproject.toml's
# `certifi>=X.Y.Z` line, read at eval time, plus the eval-time
# tripwire that guards the repo's own compositions against it. The
# overlay machinery that used to patch around a below-floor pin is
# retired (#1290, #1296): the pinned nixpkgs carries a certifi
# at the floor. This file stays as the tripwire: a future pin
# below the floor, or a floor above the pin, aborts at eval time
# here instead of failing deep in the wheel's runtime-deps
# check.
rec {
  # The floor pyproject declares, e.g. "2026.10.23". The
  # specifier's shape is "certifi>=X.Y.Z" — the version's digits
  # end at a quote, a comma, or a space, so a ceiling
  # ("certifi>=2026.10.23,<2027") reads the floor the same as the
  # bare floor does.
  version =
    let
      floorLines = builtins.filter (
        line:
        builtins.isString line
        && builtins.match ''.*"certifi>= *[0-9.]+[" ,].*'' line != null
      ) (builtins.split "\n" (builtins.readFile ../pyproject.toml));
    in
    if floorLines == [ ] then
      throw "pyproject.toml carries no certifi>= floor in the shape nix/certifi-floor.nix parses (\"certifi>=X.Y.Z\") — fix the specifier or the parser"
    else
      builtins.head (
        builtins.match ''.*"certifi>= *([0-9.]+)[" ,].*'' (builtins.head floorLines)
      );

  # The python 3.14 certifi a pkgs set carries — "0" when the set
  # has no certifi at all, so the tripwire refuses the set instead
  # of erroring on the missing attribute.
  certifiVersion = pkgs: pkgs.python314.pkgs.certifi.version or "0";

  # True when the set's own certifi clears the floor.
  metBy = pkgs: builtins.compareVersions (certifiVersion pkgs) version >= 0;

  # The tripwire the compositions apply (#785 → #1290): flake.nix
  # and devenv.nix — the two compositions that build the wheel —
  # pass their pkgs set through here. Both pin the same nixpkgs
  # revision, so a set below the floor can
  # only mean the pin moved below the floor or the floor moved
  # above the pin; the abort names the two to reconcile.
  asserted =
    pkgs:
    if metBy pkgs then
      pkgs
    else
      abort ''
        msks: this build's python 3.14 set carries certifi ${certifiVersion pkgs},
        below pyproject.toml's certifi>=${version} floor. The build
        would fail deep in the runtime-deps check; the pin and the
        floor have drifted apart — bump the nixpkgs pins (flake.lock
        and devenv.lock together) to a revision whose certifi clears
        the floor, or lower the floor to what the pin carries.
      '';
}
