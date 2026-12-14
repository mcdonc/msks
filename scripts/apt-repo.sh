#!/usr/bin/env bash
# Build the flat apt repository (#1516, part of #1511): the
# index a host registers, carried as this release's own assets.
#
# The repository is flat — Packages, Packages.gz, and Release at
# one level, the .debs they name beside them — because that is
# the one shape GitHub can serve at release scale: Pages caps a
# file at 100 MB and a site at 1 GB (a single release's .debs
# already weigh ~450 MB, and apt resolves a Packages Filename
# against the repository's base URL, so the packages cannot live
# anywhere but beside the index). The release's asset store
# carries both: the .debs the deb job built and this script's
# index over them, the exact bytes the release publishes.
#
# A host registers the release store directly:
#
#   deb [signed-by=...] https://github.com/mcdonc/msks/releases/latest/download ./
#
# for the newest release, or the per-release URL
# (releases/download/vX.Y.Z) to pin an exact one. scripts/
# apt-sign.sh signs the Release (InRelease, Release.gpg) with
# the repository key (#1515); this script builds the unsigned
# tree it signs.
#
# The index tools are the ones every flat repository on a GitHub
# store uses (#1516's survey): dpkg-scanpackages writes the
# Packages stanzas (-m holds both architectures — one version,
# two arches, reads as a duplicate otherwise) with every digest
# apt verifies, and apt-ftparchive release writes the Release
# file whose checksum tables apt accepts (a hand-rolled table
# ordering trips its parser). The one edit between the tools:
# scanpackages prefixes the Filename with ./, and the release
# asset store's redirector answers bare names, so the prefix
# leaves here.
#
# Usage (from the repo root):
#   scripts/apt-repo.sh <version> <dir>
#
# Both architectures' .debs must sit in <dir> as
# msks-<version>-<arch>.deb; the index files land beside them.
# gzip -9n keeps Packages.gz byte-stable across builds of the
# same Packages (no name, no timestamp).
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "apt-repo: $1" >&2
  exit 1
}

version="${1:?usage: apt-repo.sh <version> <dir>}"
dir="${2:?}"

for arch in amd64 arm64; do
  [ -f "$dir/msks-$version-$arch.deb" ] ||
    die "no $dir/msks-$version-$arch.deb — build both architectures first"
done

cd "$dir"

dpkg-scanpackages -m . /dev/null 2>/dev/null |
  sed 's|^Filename: \./|Filename: |' >Packages
gzip -9n -c Packages >Packages.gz

apt-ftparchive release \
  -o APT::FTPArchive::Release::Architectures="amd64 arm64" \
  . >Release

echo "apt-repo: built Packages, Packages.gz, and Release for msks $version in $dir"
