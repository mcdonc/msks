#!/bin/sh
# The .deb's postinst (#1513): dpkg calls this with "configure
# <old-version>" after the payload lands, and with
# "abort-upgrade" after a failed upgrade rolled the old payload
# back. Both want the same thing — the dynamic host
# configuration, idempotent, through the shared path the setup
# tool runs (msks.server.hostsetup.postinst, #1512): the
# accounts, the kernel settings, the helper's setuid privilege,
# the config template, and the unit's enablement. A fresh
# configure starts the daemon; the upgrade the prerm just
# stopped starts the new payload.
#
# Every other verb dpkg defines is not this script's: the prerm
# and postrm own their own.
set -e

case "$1" in
configure | abort-upgrade)
  exec /opt/msks/venv/bin/msks-deb-postinst configure
  ;;
*)
  exit 0
  ;;
esac
