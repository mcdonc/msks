#!/usr/bin/env bash
# The RPM's container install proof (#1521, the #1514 shape over
# dnf): one leg per stock distro image — fedora:45 and fedora:44,
# the two newest releases — exercising the exact bytes the
# release publishes (the rpm job's artifact, the #1456
# one-artifact contract) before the release job runs. A broken
# package — an unmet dependency, a missing file, a failing %post
# — fails the leg and holds the release.
#
# A plain container runs no systemd, and the issue asks the leg
# to prove the unit registers and the daemon starts, so the leg
# runs its image systemd-capable: the stock image with systemd
# installed at start, PID 1 after the exec (the privileged
# cgroup mounts are the jrei/systemd images' own recipe, over
# the plain image the issue names — the deb legs' own dance).
# The kvm group the unit's SupplementaryGroups names the one
# piece the dance must plant by hand — the stock fedora image
# carries it (gid 36), the guard keeps a stripped image honest.
#
# Usage (from the repo root, on a host with docker):
#   scripts/rpm-verify.sh <image> [dist/msks-<version>-1.<arch>.rpm]
#
# The RPM defaults to the x86_64 build in dist/ (the legs run on
# the x86_64 runners; the distro coverage is the issue's ask).
# RUNTIME overrides the container runtime's command (local
# testing over podman), docker the default.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "rpm-verify: $1" >&2
  exit 1
}

say() {
  echo "rpm-verify: $1"
}

image="${1:?usage: rpm-verify.sh <image> [dist/msks-<version>-1.<arch>.rpm]}"
runtime="${RUNTIME:-docker}"
name=msks-rpm-verify

# The default is a glob the shell must expand — a parameter
# default does not — so it expands here, into an array whose
# first entry the [ -e ] gate proves real.
if [ $# -ge 2 ]; then
  rpm=$2
else
  rpms=(dist/msks-*-1.x86_64.rpm)
  rpm=${rpms[0]}
fi
[ -e "$rpm" ] || die "no x86_64 .rpm in dist/ — build it first (scripts/build-rpm.sh)"
name_part="${rpm##*/}"
version="${name_part#msks-}"
version="${version%%-1.*}"

cleanup() {
  "$runtime" rm -f "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

"$runtime" rm -f "$name" >/dev/null 2>&1 || true

# --- the systemd-capable container ------------------------------------

# The stock image, systemd installed at start, PID 1 after the
# exec: the privileged flags and the cgroup mounts are what a
# systemd PID 1 needs inside a container on a cgroup v2 host.
# procps-ng rides along for the %post's own sysctl --load.
"$runtime" run -d --name "$name" --privileged \
  --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  "$image" /bin/bash -c '
    dnf install -y -q systemd procps-ng >/dev/null &&
    exec /sbin/init' ||
  die "the $image container did not start"

# The manager's own word for itself: poll until it answers
# running or degraded (dnf's systemd install takes a minute on
# a cold container, and the pre-boot answer is "offline" —
# anything not running or degraded keeps waiting). "degraded"
# passes — a container carries units the image never meant to
# run; the msksd unit is judged on its own below.
state=offline
for _attempt in $(seq 1 90); do
  state="$("$runtime" exec "$name" systemctl is-system-running \
    2>/dev/null || true)"
  case "$state" in
  running | degraded) break ;;
  esac
  sleep 2
done
case "$state" in
running | degraded) ;;
*)
  die "the container's systemd never came up (state: $state)"
  ;;
esac
say "the $image container runs systemd ($state)"

# --- the install -------------------------------------------------------

# The kvm group the unit's SupplementaryGroups names — the stock
# image carries it; the guard keeps a stripped image honest.
"$runtime" exec "$name" getent group kvm >/dev/null 2>&1 ||
  "$runtime" exec "$name" groupadd --system kvm ||
  die "planting the kvm group failed"

# dnf resolves the package's dependencies from the repositories
# and runs the %post — whose enablement (daemon-reload, enable
# --now) registers the unit and starts the daemon, the strongest
# arm of the proof. The %post talks to the manager directly, so
# the image's container policy file cannot stand between.
$runtime cp "$rpm" "$name":/root/msks.rpm ||
  die "copying the .rpm into the container failed"
# The copy lands in /root, not /tmp: Fedora's systemd mounts a
# tmpfs over /tmp the moment PID 1 starts, and a copy into it
# lands under the mount, invisible to dnf. Debian's legs copy
# into /tmp because Debian's systemd mounts nothing there.
"$runtime" exec "$name" dnf install -y /root/msks.rpm >/dev/null ||
  die "dnf could not install the .rpm (unmet dependency or failing %post — the log above names it)"
say "dnf installed $name_part on $image"

# --- the proofs --------------------------------------------------------

# Every file the package lays down: rpm -ql answers, and the
# four the acceptance criteria name are on the list.
listing="$("$runtime" exec "$name" rpm -ql msks)" ||
  die "rpm -ql msks refused"
for path in \
  /opt/msks/venv/bin/msksd \
  /usr/lib/systemd/system/msksd.service \
  /usr/libexec/msks/virtiofsd-as \
  /usr/bin/cloud-hypervisor; do
  printf '%s\n' "$listing" | grep -x "$path" >/dev/null ||
    die "rpm -ql does not list $path"
done

# The venv at its install path: the relocation the builder
# performs, answered by the package's own console script.
word="$("$runtime" exec "$name" /opt/msks/venv/bin/msks --version)" ||
  die "the venv's msks did not answer --version"
printf '%s\n' "$word" | grep -x "msks $version" >/dev/null ||
  die "the venv answered '$word', not 'msks $version'"

# The unit registered and the daemon running — the %post's
# enablement, judged by the manager itself.
"$runtime" exec "$name" systemctl is-enabled --quiet msksd ||
  die "the msksd unit is not enabled"
"$runtime" exec "$name" systemctl is-active --quiet msksd ||
  {
    "$runtime" exec "$name" journalctl -u msksd --no-pager \
      2>/dev/null | tail -30 >&2 || true
    die "the msksd unit is not active — the journal above names the cause"
  }

say "$image: the package installed, its files listed, and msksd enabled and running"
