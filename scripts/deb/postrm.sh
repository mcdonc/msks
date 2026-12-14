#!/bin/sh
# The .deb's postrm (#1513): dpkg calls this after the payload
# is gone, so the venv that carried the shared configuration
# module is gone too — plain shell alone. A purge removes the
# daemon's state directory (#1513's acceptance: the VM overlays,
# images, and secrets under /var/lib/msksd) and the kernel files
# the postinst generated; the daemon's config file
# /etc/msks/msksd.yaml stays (the operator's settings, the setup
# tool's own uninstall rule). The two file paths are the Python
# constants' own (hostsetup/kernel.py: SYSCTL_FILE,
# MODULES_FILE), paired here in the one script that cannot
# import them.
set -e

case "$1" in
purge)
  rm -rf /var/lib/msksd
  rm -f /etc/sysctl.d/msks-egress.conf
  rm -f /etc/modules-load.d/msks.conf
  if command -v sysctl >/dev/null 2>&1; then
    sysctl --system >/dev/null 2>&1 || true
  fi
  ;;
esac

# The manager forgets the unit dpkg just removed. Best effort:
# a container or another init has no manager to tell.
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload >/dev/null 2>&1 || true
fi

exit 0
