#!/usr/bin/env bash
# The RPM's pack step (#1521), run INSIDE the stock Fedora
# container scripts/build-rpm.sh starts: rpmbuild over the
# staged payload (already at /topdir/SOURCES/payload — the
# shared staging scripts/build-pkg-payload.sh laid it down on
# the host), the spec the builder wrote beside it, the artifact
# moved into /repo/dist and handed back to the invoking user,
# and the built package's own probes run with the rpm that
# built it — the fields, and the files the acceptance criteria
# name, rpm -ql answering for every one of them after install.
#
# The environment carries the whole contract: PKG_ARCH,
# PKG_VERSION, OUT (the dist/ path the artifact lands at), and
# UID_ARG/GID_ARG (the invoking user the artifact is chowned
# to — rpmbuild writes as the container's root).
set -euo pipefail

# rpmbuild writes as the container's root; every path the run
# touches returns to the invoking user on the way out — success
# or failure — or the builder's host-side exit trap cannot
# remove what the container left behind.
trap 'chown -R "$UID_ARG:$GID_ARG" /topdir "/repo/$OUT" 2>/dev/null || true' EXIT

dnf install -y -q rpm-build >/dev/null
rpmbuild -bb --target "$PKG_ARCH" --define "_topdir /topdir" \
  /topdir/SPECS/msks.spec

# The built package's name carries the spec's Release field;
# find it rather than assume it.
rpm_file="$(find "/topdir/RPMS/$PKG_ARCH" -name 'msks-*.rpm' | head -1)"
[ -n "$rpm_file" ] && [ -f "$rpm_file" ] || {
  echo "pack: rpmbuilt no msks package under /topdir/RPMS/$PKG_ARCH" >&2
  exit 1
}
mkdir -p "/repo/$(dirname "$OUT")"
mv "$rpm_file" "/repo/$OUT"
# rpmbuild wrote as the container's root; hand both the
# artifact and the build tree back to the invoking user — the
# builder's own exit trap removes the work tree from the host,
# and it cannot remove root-owned files.
chown "$UID_ARG:$GID_ARG" "/repo/$OUT"
chown -R "$UID_ARG:$GID_ARG" /topdir

# The built package's own probes. grep reads the whole listing
# (no -q: an early exit SIGPIPEs rpm's query over a payload
# this size).
[ "$(rpm -q --qf '%{VERSION}' -p "/repo/$OUT")" = "$PKG_VERSION" ] ||
  {
    echo "pack: the package's Version field is not $PKG_VERSION" >&2
    exit 1
  }
[ "$(rpm -q --qf '%{ARCH}' -p "/repo/$OUT")" = "$PKG_ARCH" ] ||
  {
    echo "pack: the package's Architecture field is not $PKG_ARCH" >&2
    exit 1
  }
listing="$(rpm -ql -p "/repo/$OUT")"
printf '%s\n' "$listing" | grep "opt/msks/venv/bin/msksd" >/dev/null ||
  {
    echo "pack: the package lists no /opt/msks/venv/bin/msksd" >&2
    exit 1
  }
printf '%s\n' "$listing" | grep "opt/msks/venv/bin/msks-rpm-postinst" >/dev/null ||
  {
    echo "pack: the package lists no msks-rpm-postinst console script" >&2
    exit 1
  }
printf '%s\n' "$listing" | grep "usr/lib/systemd/system/msksd.service" >/dev/null ||
  {
    echo "pack: the package lists no unit" >&2
    exit 1
  }
printf '%s\n' "$listing" | grep "usr/libexec/msks/virtiofsd-as" >/dev/null ||
  {
    echo "pack: the package lists no helper" >&2
    exit 1
  }
printf '%s\n' "$listing" | grep "usr/bin/cloud-hypervisor" >/dev/null ||
  {
    echo "pack: the package lists no VMM" >&2
    exit 1
  }

echo "build-rpm: built /repo/$OUT ($(du -h --apparent-size "/repo/$OUT" | cut -f1))"
