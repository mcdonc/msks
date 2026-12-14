#!/usr/bin/env bash
# Build the dnf repository (#1521, the RPM path's index): the
# metadata a host registers, carried on this repo's Pages site.
#
# The repository is split — the one shape GitHub can serve at
# release scale for dnf: createrepo_c writes primary.xml with
# absolute location hrefs (--location-prefix), the packages are
# fetched by those URLs from the release's own asset store (the
# same store the apt tree registers, the #1456 one-artifact
# bytes), and the metadata itself lives on the Pages site
# because dnf demands <baseurl>/repodata/repomd.xml and GitHub
# renames release assets that carry slashes in their names —
# the release store cannot serve a repodata/ path, and Pages
# (a 100 MB per-file cap, a 1 GB site cap) cannot serve the
# ~240 MB packages. Each half serves what it can:
#
#   https://mcdonc.github.io/msks/dnf/<version>/  the per-release
#        repository, immutable — a host pins an exact version
#   https://mcdonc.github.io/msks/dnf/stable/    the mutable
#        repository, rewritten to the newest release's metadata
#
# Both trees' hrefs point at the release download URL of the
# release they describe, so the bytes a host installs are the
# release's own assets. The metadata records every package
# digest; scripts/rpm-sign.sh signs repomd.xml with the
# repository key (#1515), and dnf's repo_gpgcheck verifies that
# signature before it trusts the digests — the same chain of
# trust the apt tree's signed Release holds, with the packages
# themselves carrying no signature (the install legs prove the
# exact bytes the release publishes).
#
# The metadata is built by the real toolchain: createrepo_c
# runs inside a stock Fedora container (scripts/rpm/
# repo-in-container.sh), so the index dnf parses is written by
# the implementation dnf consumes.
#
# Usage (from the repo root, on a host with docker or podman):
#   scripts/rpm-repo.sh <tag> <rpms-dir> <out-dir>
#
# The tag names the release whose asset URLs the hrefs carry
# (vX.Y.Z); both architectures' RPMs must sit in <rpms-dir> as
# msks-<version>-1.<arch>.rpm; repodata/ lands in <out-dir>.
# RUNTIME overrides the container runtime's command (local
# testing over podman), docker the default; BUILD_IMAGE
# overrides the stock Fedora image the toolchain runs in
# (fedora:45, the same pin build-rpm.sh packs in).
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "rpm-repo: $1" >&2
  exit 1
}

say() {
  echo "rpm-repo: $1"
}

tag="${1:?usage: rpm-repo.sh <tag> <rpms-dir> <out-dir>}"
rpms_dir="${2:?}"
out_dir="${3:?}"

case "$tag" in
v*) ;;
*) die "the tag must carry the v prefix (vX.Y.Z), not '$tag'" ;;
esac
version="${tag#v}"

# The release download URL the hrefs point at, derived from the
# origin remote the release job checks out (a fork's local run
# points at the fork's own releases — the honest hrefs for that
# tree). Every remote spelling an Actions checkout or a local
# clone carries lands on owner/name: the scp form's git@host:
# and the https form's host component both strip away, with any
# user or port riding inside the component that leaves.
remote="$(git config --get remote.origin.url)" ||
  die "no origin remote — the hrefs need the release store's URL"
case "$remote" in
https://* | http://* | ssh://* | git@*)
  ;;
*)
  die "the origin remote is not a GitHub URL: $remote — the hrefs need the release store"
  ;;
esac
slug="${remote%.git}"
slug="${slug#*://}" # the scheme: https:// and ssh://
slug="${slug#*:}"   # the scp form's git@host:
# An https URL carries the host as a third leading component
# (github.com/owner/repo); the scp form already lost it
# (owner/repo). Strip it when it is there.
case "$slug" in
*/*/*) slug="${slug#*/}" ;;
esac
case "$slug" in
*/*) ;;
*) die "the origin remote is not owner/name: $remote" ;;
esac
case "${slug%%/*}" in
"" | *" "* | "." | "..")
  die "the origin remote is not owner/name: $remote"
  ;;
esac
prefix="https://github.com/$slug/releases/download/$tag"

# Both architectures must sit in the directory the index covers.
for arch in x86_64 aarch64; do
  rpm="$rpms_dir/msks-$version-1.$arch.rpm"
  [ -f "$rpm" ] ||
    die "no $rpm — build both architectures first (scripts/build-rpm.sh)"
done

runtime="${RUNTIME:-docker}"
build_image="${BUILD_IMAGE:-fedora:45}"

mkdir -p "$out_dir"
"$runtime" run --rm \
  -v "$ROOT:/repo" \
  -e RPMS_DIR="/repo/$rpms_dir" \
  -e OUT_DIR="/repo/$out_dir" \
  -e PREFIX="$prefix" \
  -e UID_ARG="$(id -u)" -e GID_ARG="$(id -g)" \
  "$build_image" bash /repo/scripts/rpm/repo-in-container.sh

say "built $out_dir/repodata for msks $version (hrefs under $prefix)"
