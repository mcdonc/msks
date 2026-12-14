#!/usr/bin/env bash
# The .deb's container install proof (#1514, part of #1511): one
# leg per stock distro image — debian:trixie and ubuntu:26.04 —
# exercising the exact bytes the release publishes (the deb job's
# artifact, the #1456 one-artifact contract) before the release
# job runs. A broken package — an unmet dependency, a missing
# file, a failing postinst — fails the leg and holds the release.
#
# A plain container runs no systemd, and the issue asks the leg
# to prove the unit registers and the daemon starts, so the leg
# runs its image systemd-capable: the stock image with systemd
# installed at start, PID 1 after the exec (the privileged
# cgroup mounts are the jrei/systemd images' own recipe, over
# the plain image the issue names). The kvm group the unit's
# SupplementaryGroups names is the one piece the dance must
# plant by hand — a host with the KVM stack carries it; a
# container has none.
#
# Usage (from the repo root, on a host with docker):
#   scripts/deb-verify.sh <image> [dist/msks-<version>-<arch>.deb]
#
# The .deb defaults to the amd64 build in dist/ (the legs run on
# the x86_64 runners; the distro coverage is the issue's ask).
# RUNTIME overrides the container runtime's command (local
# testing over podman), docker the default.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "deb-verify: $1" >&2
  exit 1
}

say() {
  echo "deb-verify: $1"
}

image="${1:?usage: deb-verify.sh <image> [dist/msks-<version>-<arch>.deb]}"
runtime="${RUNTIME:-docker}"
name=msks-deb-verify

# The default is a glob the shell must expand — a parameter
# default does not — so it expands here, into an array whose
# first entry the [ -e ] gate proves real.
if [ $# -ge 2 ]; then
  deb=$2
else
  debs=(dist/msks-*-amd64.deb)
  deb=${debs[0]}
fi
[ -e "$deb" ] || die "no amd64 .deb in dist/ — build it first (scripts/build-deb.sh)"
name_part="${deb##*/}"
version="${name_part#msks-}"
version="${version%-[a-z0-9]*.deb}"

cleanup() {
  "$runtime" rm -f "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

"$runtime" rm -f "$name" >/dev/null 2>&1 || true

# --- the systemd-capable container ------------------------------------

# The stock image, systemd installed at start, PID 1 after the
# exec: the privileged flags and the cgroup mounts are what a
# systemd PID 1 needs inside a container on a cgroup v2 host.
"$runtime" run -d --name "$name" --privileged \
  --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  "$image" /bin/bash -c '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq &&
    apt-get install -y -qq systemd-sysv procps >/dev/null &&
    exec /sbin/init' ||
  die "the $image container did not start"

# The manager's own word for itself: poll until it answers
# running or degraded (apt's systemd install takes a minute on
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

# The kvm group the unit's SupplementaryGroups names — a host
# with the KVM stack carries it, the container does not.
"$runtime" exec "$name" groupadd --system kvm ||
  die "planting the kvm group failed"

# apt resolves the package's dependencies from the archive and
# runs the postinst — whose enablement (daemon-reload, enable
# --now) registers the unit and starts the daemon, the strongest
# arm of the proof. The postinst talks to the manager directly,
# so the image's container policy file cannot stand between.
"$runtime" cp "$deb" "$name":/root/msks.deb ||
  die "copying the .deb into the container failed"
# The copy lands in /root, not /tmp: trixie's systemd mounts a
# tmpfs over /tmp the moment PID 1 starts, and a copy into it
# lands under the mount, invisible to apt (rpm-verify's own
# dance, where Fedora's systemd has always mounted it).
"$runtime" exec -e DEBIAN_FRONTEND=noninteractive "$name" \
  apt-get install -y /root/msks.deb >/dev/null ||
  die "apt could not install the .deb (unmet dependency or failing postinst — the log above names it)"
say "apt installed $name_part on $image"

# --- the proofs --------------------------------------------------------

# Every file the package lays down: dpkg -L answers, and the
# four the acceptance criteria name are on the list.
listing="$("$runtime" exec "$name" dpkg -L msks)" ||
  die "dpkg -L msks refused"
for path in \
  /opt/msks/venv/bin/msksd \
  /usr/lib/systemd/system/msksd.service \
  /usr/libexec/msks/virtiofsd-as \
  /usr/bin/cloud-hypervisor; do
  printf '%s\n' "$listing" | grep -x "$path" >/dev/null ||
    die "dpkg -L does not list $path"
done

# The venv at its install path: the relocation the builder
# performs, answered by the package's own console script.
word="$("$runtime" exec "$name" /opt/msks/venv/bin/msks --version)" ||
  die "the venv's msks did not answer --version"
printf '%s\n' "$word" | grep -x "msks $version" >/dev/null ||
  die "the venv answered '$word', not 'msks $version'"

# The unit registered and the daemon running — the postinst's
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
