#!/bin/sh
# msks (#1428): the per-user managed pi install's bin dir, where
# the launcher rides. Every login shell reaches this through
# /etc/profile's profile.d loop; $HOME resolves per user, root
# included. The guard keeps PATH clean when a shell sources this
# twice (root's login chain on Debian runs /etc/profile once, but
# a nested login shell inherits PATH already carrying the dir).
case ":$PATH:" in
*":$HOME/.local/bin:"*) ;;
*)
  PATH="$HOME/.local/bin:$PATH"
  export PATH
  ;;
esac
