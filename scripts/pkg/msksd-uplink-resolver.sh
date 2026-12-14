#!/bin/sh
# The egress uplink resolver the .deb's unit runs at every start
# (#1513, the NixOS module's own #1295 shape): read the default
# route's device off ip(8) and write it as the
# MSKSD_EGRESS_UPLINK line of the environment file whose path
# the unit's command line hands it. The unit reads that file
# (EnvironmentFile) fresh for each command it spawns, so the
# daemon start picks up the route the pre-start just read — and
# a start that finds no default route fails saying so, with the
# restart loop picking the route up when it arrives.
#
# The unit runs this as the daemon's own account, against the
# unit's RuntimeDirectory (/run/msks, owned msksd) — the one
# directory the resolver writes.
#
# An operator who pins the uplink himself (the daemon's
# /etc/msks/msksd.yaml) makes this script's answer moot: the
# settings layer reads the file's value beside this variable's,
# and either spelling wins over the default.
set -eu

dest=$1

dev=$(ip -4 route show default | awk '
  {
    for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }
  }')

if [ -z "$dev" ]; then
  echo "msksd: no default route to NAT egress behind; set egress uplink in /etc/msks/msksd.yaml" >&2
  exit 1
fi

printf 'MSKSD_EGRESS_UPLINK=%s\n' "$dev" >"$dest"
