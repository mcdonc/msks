#!/usr/bin/env bash
# The dnf repository's metadata step (#1521), run INSIDE the stock
# Fedora container scripts/rpm-repo.sh starts: createrepo_c over
# the release's RPMs, with --location-prefix writing the absolute
# hrefs the split model needs (dnf cannot resolve a flat
# release-asset store the way apt resolves a Packages Filename
# against the base URL — it demands <baseurl>/repodata/repomd.xml,
# and GitHub renames release assets that carry slashes, so the
# metadata cannot live in the release store; it lives on the
# Pages site, and the packages are fetched by their absolute
# URLs). The environment carries the whole contract: RPMS_DIR
# (the directory holding the RPMs, under /repo), OUT_DIR (where
# repodata/ lands, under /repo), and PREFIX (the release download
# URL the hrefs name). The output is unsigned — scripts/
# rpm-sign.sh signs the repomd with the repository key, the apt
# tree's own.
set -euo pipefail

# createrepo_c writes as the container's root; the output
# returns to the invoking user on the way out — success or
# failure — or a failed local run leaves a root-owned
# dist-dnf/ the next run cannot remove.
trap 'chown -R "$UID_ARG:$GID_ARG" "$OUT_DIR" 2>/dev/null || true' EXIT

dnf install -y -q createrepo_c >/dev/null

# A plain createrepo_c pass: --no-database (dnf reads the xml
# metadata, not sqlite), --location-prefix the release store's
# download URL, the output the repodata/ directory the .repo
# entry's baseurl points at.
createrepo_c --no-database --location-prefix "$PREFIX" \
  --outputdir "$OUT_DIR" "$RPMS_DIR"

# The probe: every primary.xml location href is an absolute URL
# under the prefix, it names an RPM that exists, and the count
# matches the directory — createrepo_c skips an RPM it cannot
# parse (a warning in its own words), and a skipped package is
# a broken index, not a warning. createrepo_c 1.2.6 compresses
# with zstd, so the probe reads the .zst.
primary="$(find "$OUT_DIR/repodata" -name '*primary.xml.zst' | head -1)"
[ -f "$primary" ] || {
  echo "repo: no primary.xml.zst under $OUT_DIR/repodata" >&2
  exit 1
}
count=0
while IFS= read -r href; do
  [ -n "$href" ] || continue
  href="${href#href=\"}"
  href="${href%\"}"
  case "$href" in
  "$PREFIX"/msks-*.rpm) ;;
  *)
    echo "repo: a location href is not under the prefix: $href" >&2
    exit 1
    ;;
  esac
  [ -f "$RPMS_DIR/${href##*/}" ] || {
    echo "repo: a location href names no RPM: $href" >&2
    exit 1
  }
  count=$((count + 1))
done < <(zstdcat "$primary" | grep -o 'href="[^"]*"')
rpm_count=$(find "$RPMS_DIR" -maxdepth 1 -name '*.rpm' | wc -l)
[ "$count" -eq "$rpm_count" ] || {
  echo "repo: the primary.xml carries $count location(s) for $rpm_count RPM(s) — an RPM the indexer skipped" >&2
  exit 1
}

# createrepo_c wrote as the container's root; hand the output
# back to the invoking user.
chown -R "$UID_ARG:$GID_ARG" "$OUT_DIR"

echo "rpm-repo: built repodata over $count package(s) with hrefs under $PREFIX"
