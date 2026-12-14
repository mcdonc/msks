#!/bin/sh
# The .deb's prerm (#1513): dpkg calls this before the payload
# leaves, with the verb that says why. An upgrade stops the
# daemon — waited out, workspaces' graceful stop included, the
# same stop the setup tool's uninstall performs — and the
# postinst that follows the unpack starts the new payload. A
# removal stops and disables: the enablement symlink is this
# package's to clear, because dpkg removes only the files it
# laid down. A failed stop holds the removal (dpkg can force
# past it), the tool's own rule: a wedged daemon never leaves
# silently.
set -e

case "$1" in
upgrade | failed-upgrade | deconfigure)
  exec /opt/msks/venv/bin/msks-deb-postinst stop
  ;;
remove)
  exec /opt/msks/venv/bin/msks-deb-postinst disable
  ;;
*)
  exit 0
  ;;
esac
