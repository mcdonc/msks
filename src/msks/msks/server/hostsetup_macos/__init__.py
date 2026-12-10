"""``msks-setup-macos-host`` (#676): the macOS host setup's CLI —
the tool that takes a stock Apple-Silicon Mac to a working
msksd.

The tool's phases live in the client's package
(:mod:`msks.client.hostsetup_macos`, #1457's move: the phases
are a host-side installer the GUI's onboarding window drives
in-process): the host check, the msksd VM, the in-VM bootstrap,
the verify pass, the client config, and the login agent. This
package holds the CLI's own surface over them — the entry that
composes all ten phases in order (the six above beside the
host-side venv, the brew-prefix links, and the dictation
engines this package keeps), the ``--check`` doctor rows over
the daemon's own vocabulary, and the argument surface the
console script parses.

1. **The host check** — Apple Silicon (the guest images are
   aarch64 and nested virtualization is the Apple Virtualization
   framework), and a Lima at the template's floor (2.2.1, the
   version the template's own expansions were verified against).
   A Lima the Mac does not carry installs through brew (#699) —
   the stock-Mac step this tool runs itself; a Mac without brew
   names the Homebrew line and stops.
2. **The host-side venv (#1118)** — the shared install at
   ``/opt/msks`` (the venv, uv's managed 3.14 parked beside it,
   the bootstrap uv): the brew-prefix links point into its bin,
   so a second user's bare ``msks`` resolves and runs through
   them instead of dying on the installing user's home.
   ``/opt`` is root-owned ground on macOS, so the tool takes a
   privileged step at each end of the shared install: sudo
   creates the tree owned by the installing user, and the
   uninstall mirror's ``sudo rmdir`` takes the emptied root back
   out (#1248). The tree's contents are the user's own, so they
   go without sudo. Everything under the root stays
   user-writable and world-readable, and the rest of the tool
   keeps its no-sudo shape.
3. **The client links (#719, #734)** — ``msks`` and
   ``msks-term-popup`` linked into the brew prefix's bin dir
   (``$(brew --prefix)/bin`` — the Homebrew the tool already
   requires for Lima): user-owned and on PATH for every brew
   user, each pointing into the shared ``/opt/msks`` install
   (phase 2's landing, #1118; the bin beside this tool stays
   the fallback). A foreign file at a path refuses by name; a
   dangling link re-points (stale by definition);
   ``--uninstall`` removes both.
4. **The dictation prerequisites (#1216)** — the GUI's dictate
   pill calls the PipeWire names a stock Mac does not carry
   (``pw-record``, ``pw-cat``, ``notify-send``) beside
   ``whisper-cli``. The phase brews the two real engines the Mac
   can hold (``whisper.cpp`` for ``whisper-cli``, ``ffmpeg`` for
   capture) and lands three shims at the brew prefix's bin. Each
   shim carries the tool's sentinel: a re-run refreshes its own,
   a foreign file at a path refuses by name, and the uninstall
   arm removes only the tool's; the brew packages stay (shared
   packages, the Linux tools' own rule).

``--check`` runs the verify pass alone — the macOS doctor row
set: Lima, the VM, the nested-virtualization marker, virtiofsd
inside the VM, the listener, the client config, the login agent,
the dictation prerequisites — and mutates nothing: a missing
Lima refuses with the run-the-tool remedy, never an install.
``--uninstall`` stops and deletes the VM, its login agent, the
brew-prefix client links, the dictation shims, and the shared
``/opt/msks`` host install (Lima and the client config stay, and
the summary names them). Every phase is idempotent: re-run any
time; a rerun preserves the token, the CA, and the daemon's
state.

The phases are callables over one :class:`Runner` (the subprocess
seam: limactl, brew, uv, sudo, launchctl's load steps, and the
in-VM ``limactl shell``), each answering a
:class:`PhaseResult`. Brew and sudo are caller-chosen: this
tool's caller brews and takes the privileged step; the app's
caller (phase 2, #1448) brings its own bundled limactl, never
brews, and never escalates. The CLI composes the same callables
the app's onboarding window drives — its output and exit codes
are pinned byte-for-byte by the suite's snapshot test.
"""

import os as os
import shutil as shutil
import socket as socket
import ssl as ssl
import subprocess as subprocess
import sys as sys
import time as time
from pathlib import Path as Path

from . import (
    dictation,
    entry,
    hostvenv,
    links,
    skew,
)
from .dictation import (
    SENTINEL,
    SHIM_NAMES,
    dictation_bin_dir,
    dictation_prereqs,
    dictation_row,
    install_dictation,
    remove_dictation_shims,
)
from .entry import (
    main,
    parse_args,
    refuse_readonly_shape,
    refuse_root,
    run_setup,
    shape_from_args,
    uninstall_closing_line,
    validate_shape,
)
from .hostvenv import (
    ensure_shared_root,
    host_venv,
    install_host_venv,
    remove_host_venv,
)
from .links import (
    CLIENT_COMMANDS,
    FALLBACK_BREW_BINS,
    brewed_prefix,
    client_link_answer,
    client_link_path,
    client_link_row,
    client_links,
    client_sibling,
    link_client_mac,
    link_one_client,
    remove_client_link,
    remove_one_client_link,
)
from .skew import (
    check_rows,
    check_skew_remedy,
    client_side_rows,
    daemon_version,
    nested_marker,
    nfq_binding_state,
    skew_row,
    virtiofsd_state,
)

#: The package's own modules, the patch walker's list (#1455's
#: suite patches a name on every submodule that carries it; the
#: moved phases' walker list lives on the client package).
SUBMODULES = (
    entry,
    hostvenv,
    skew,
    links,
    dictation,
)

__all__ = [
    "CLIENT_COMMANDS",
    "FALLBACK_BREW_BINS",
    "brewed_prefix",
    "SENTINEL",
    "SHIM_NAMES",
    "check_rows",
    "check_skew_remedy",
    "client_link_answer",
    "client_link_path",
    "client_link_row",
    "client_links",
    "client_side_rows",
    "client_sibling",
    "daemon_version",
    "dictation",
    "dictation_bin_dir",
    "dictation_prereqs",
    "dictation_row",
    "ensure_shared_root",
    "entry",
    "host_venv",
    "hostvenv",
    "install_dictation",
    "install_host_venv",
    "link_client_mac",
    "link_one_client",
    "links",
    "main",
    "nested_marker",
    "nfq_binding_state",
    "parse_args",
    "refuse_readonly_shape",
    "refuse_root",
    "remove_client_link",
    "remove_dictation_shims",
    "remove_host_venv",
    "remove_one_client_link",
    "run_setup",
    "shape_from_args",
    "skew",
    "skew_row",
    "uninstall_closing_line",
    "validate_shape",
    "virtiofsd_state",
]
