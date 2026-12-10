"""``msks-setup-macos-host`` (#676): the macOS host setup — the
tool that takes a stock Apple-Silicon Mac to a working msksd.

The Linux setup tools (``msks-setup-debian-host``, ``-fedora-``)
prepare a host msksd runs on directly; on macOS the daemon runs
inside its own Lima VM, so this tool's phases compose the pieces
the other tools never see:

1. **The host check** — Apple Silicon (the guest images are
   aarch64 and nested virtualization needs the Apple Virtualization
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
3. **The msksd VM** — created from the template that ships in the
   wheel (``server/assets/msksd-vm.yaml``, #671: vz, nested
   virtualization, the invoking user's home mounted under the
   reserved ``/mnt/msks`` prefix) with the daemon's port forward
   appended — the one piece the template leaves to this tool,
   because the port is a deployment choice. The sizing flags
   (``--cpus``, ``--memory``, ``--disk``, #721) render over the
   template's own three lines at creation and re-apply on every
   rerun: a changed value stops the VM, edits its instance, and
   starts it again — running workspaces stop with the VM, and
   each starts again with ``msks start`` — while equal
   values change nothing, and the disk only grows (Lima resizes
   the data disk at the next start, and cloud-init grows the
   guest's filesystem with it). A run without
   ``--port`` talks through the forward the existing VM already
   carries (#699: the forward is fixed at creation, so the VM's
   own answer is this deployment's port); an explicit ``--port``
   that disagrees with it stays the named recreation refusal.
4. **The in-VM bootstrap** — the daemon's Debian tool set
   (egress plumbing, volume trio, seed tooling) and its kernel
   routing setting, the pinned cloud-hypervisor static release,
   the wheel installed into /opt/msks
   (the PyPI release matching this tool's version, or ``--wheel``
   for a build in hand), ``/etc/msks/msksd.yaml`` written (the daemon
   on the forwarded port, host-share mode ``prefix`` — the
   reserved-prefix geometry the template mounted, the invoking
   user's home the default allowed root), and a systemd unit that
   starts msksd at boot.
5. **The verify pass** — the daemon's TLS listener answers
   through the forward; the CA and the bootstrap token come back
   out, the chain proven against the fetched CA before anything
   is written (#733), and the CA written under
   ``~/.config/msks/``.
6. **The client config and the login agent** — ``msks.yaml`` itself
   (the client's own config tree): a daemon alias pointing a bare
   ``msks`` at the forward (``url``, ``token_file``, ``cafile`` —
   the token written beside the CA), so every CLI invocation
   reaches the daemon with no exports in the shell profile; and a
   launchd agent that runs ``limactl start msksd`` at login —
   kickstarted when installed, so the VM starts through the
   agent immediately too — so the daemon answers after a reboot.
   The config is written only when the file is missing; an
   existing file stays exactly as it is, whatever wrote it
   (#730). When the file on disk reaches this daemon — the one
   the run wrote, or an existing one whose active alias dials
   this forward — it is the dial, and the run's last line names
   it (#1238), listing any connection variable the shell
   carries, since each outranks the file. The shell exports and
   the alias block to paste into the file print only when the
   kept file points elsewhere.
7. **The client links (#719, #734)** — ``msks`` and
   ``msks-term-popup`` linked into the brew prefix's bin dir
   (``$(brew --prefix)/bin`` — the Homebrew the tool already
   requires for Lima): user-owned and on PATH for every brew
   user, each pointing into the shared ``/opt/msks`` install
   (phase 2's landing, #1118; the bin beside this tool stays
   the fallback). The popup command rides beside
   ``msks`` because an ``open``-opened terminal window resolves
   its command on a fresh login PATH — nothing from the shell
   that spawned it passes through (#734). A foreign file at a
   path refuses by name; a dangling link re-points (stale by
   definition); ``--uninstall`` removes both.
8. **The dictation prerequisites (#1216)** — the GUI's dictate
   pill calls the PipeWire names a stock Mac does not carry
   (``pw-record``, ``pw-cat``, ``notify-send``) beside
   ``whisper-cli``. The phase brews the two real engines the Mac
   can hold (``whisper.cpp`` for ``whisper-cli``, ``ffmpeg`` for
   capture) and lands three shims at the brew prefix's bin —
   ``pw-record`` answering the client's raw-capture contract
   over ffmpeg's avfoundation, ``pw-cat`` over ``afplay``, and
   ``notify-send`` over ``osascript``. Each shim carries the
   tool's sentinel: a re-run refreshes its own, a foreign file
   at a path refuses by name, and the uninstall arm removes only
   the tool's; the brew packages stay (shared packages, the
   Linux tools' own rule).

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

The phases are callables (#1455): one per phase — ``host_check``,
``vm_image``, ``vm_create``, ``bootstrap``, ``verify``,
``client_config``, ``login_agent`` (the app's onboarding rows,
#1457), beside ``host_venv``, ``client_links``, and
``dictation_prereqs`` (the CLI's own) — each over one
:class:`Runner` (the subprocess seam: limactl, brew, uv, sudo,
launchctl's load steps, and the in-VM ``limactl shell``), each
answering a :class:`PhaseResult` (outcome, lines, remedy,
commands, the payload later phases read). Brew and sudo are caller-chosen:
the CLI's caller brews and takes the privileged step; the app's
caller (phase 2, #1448) brings its own bundled limactl, never
brews, and never escalates. The CLI composes the same callables
— its output and exit codes are pinned byte-for-byte by the
suite's snapshot test.
"""

import os as os
import shutil as shutil
import socket as socket
import ssl as ssl
import subprocess as subprocess
import sys as sys
import time as time
from pathlib import Path as Path

from ...client.config import default_config_path as default_config_path
from ..hostsetup.venv import UV_PIN
from . import (
    agent,
    base,
    clientconfig,
    dictation,
    entry,
    hostcheck,
    hostvenv,
    links,
    skew,
    vm,
)
from . import (
    bootstrap as bootstrap_module,
)
from . import (
    verify as verify_module,
)
from .agent import (
    AGENT_LABEL,
    AGENT_LOG,
    AGENT_PLIST,
    MAC_CA,
    MAC_TOKEN,
    MANAGED_ALIAS,
    MANAGED_HEADER,
    agent_loaded,
    agent_plist,
    ensure_agent,
    limactl_path,
    login_agent,
    remove_agent,
    unload_agent,
)
from .base import (
    CH_SHA256,
    CH_URL,
    LIMA_FLOOR,
    PORT,
    SHAPE_FLOORS,
    TOOL,
    VM_CONF,
    VM_NAME,
    VM_PACKAGES,
    VM_PORT,
    VM_PREFIX,
    VM_STATE,
    VM_UNIT,
    Command,
    Lines,
    MacSetupError,
    Outcome,
    PhaseResult,
    Runner,
    Tell,
    demand,
    fetch_vm_file,
    phase_done,
    phase_failed,
    phase_skipped,
    say,
)
from .bootstrap import (
    bootstrap,
    bootstrap_script,
    bootstrap_vm,
    refuse_dev_build,
    vm_version,
)
from .clientconfig import (
    CONNECTION_ENV_VARS,
    active_daemon_entry,
    alias_entry,
    alias_stanza,
    client_config_body,
    client_config_row,
    config_is_the_dial,
    dial_line,
    ensure_client_config,
    entry_points_at,
    existing_config_status,
    exported_connection_settings,
    identity_examples,
    points_at_this_daemon,
    write_private,
)
from .dictation import (
    DICTATION_FORMULAS,
    SENTINEL,
    SHIM_NAMES,
    dictation_bin_dir,
    dictation_prereqs,
    dictation_row,
    install_dictation,
    missing_engines,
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
from .hostcheck import (
    check_chip_class,
    check_host,
    host_check,
    install_lima,
    lima_after_install,
    lima_version_output,
    lima_version_tuple,
    require_lima,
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
from .verify import (
    client_config,
    client_preset,
    verify,
    verify_chain,
    verify_daemon,
)
from .vm import (
    adopted_port,
    apply_shape,
    create_vm,
    delete_vm,
    edit_command,
    ensure_vm,
    forward_host_port,
    instance_shape,
    instance_yaml,
    listing_entries,
    planned_changes,
    refuse_disk_shrink,
    resolved_port,
    say_shape,
    vm_create,
    vm_entry,
    vm_image,
)

SUBMODULES = (
    base,
    hostcheck,
    hostvenv,
    vm,
    bootstrap_module,
    verify_module,
    clientconfig,
    agent,
    skew,
    links,
    dictation,
    entry,
)

__all__ = [
    "CH_SHA256",
    "CH_URL",
    "LIMA_FLOOR",
    "MacSetupError",
    "PORT",
    "SHAPE_FLOORS",
    "TOOL",
    "UV_PIN",
    "VM_CONF",
    "VM_NAME",
    "VM_PACKAGES",
    "VM_PORT",
    "VM_PREFIX",
    "VM_STATE",
    "VM_UNIT",
    "Command",
    "Lines",
    "Outcome",
    "PhaseResult",
    "Runner",
    "Tell",
    "demand",
    "phase_done",
    "phase_failed",
    "phase_skipped",
    "say",
    "host_check",
    "check_chip_class",
    "check_host",
    "install_lima",
    "lima_after_install",
    "lima_version_output",
    "lima_version_tuple",
    "require_lima",
    "host_venv",
    "ensure_shared_root",
    "install_host_venv",
    "remove_host_venv",
    "vm_image",
    "vm_create",
    "adopted_port",
    "apply_shape",
    "create_vm",
    "delete_vm",
    "edit_command",
    "ensure_vm",
    "forward_host_port",
    "instance_shape",
    "instance_yaml",
    "listing_entries",
    "planned_changes",
    "refuse_disk_shrink",
    "resolved_port",
    "say_shape",
    "vm_entry",
    "bootstrap",
    "bootstrap_script",
    "bootstrap_vm",
    "refuse_dev_build",
    "vm_version",
    "verify",
    "verify_chain",
    "verify_daemon",
    "client_config",
    "client_preset",
    "active_daemon_entry",
    "alias_entry",
    "alias_stanza",
    "client_config_body",
    "client_config_row",
    "config_is_the_dial",
    "CONNECTION_ENV_VARS",
    "dial_line",
    "ensure_client_config",
    "entry_points_at",
    "existing_config_status",
    "exported_connection_settings",
    "identity_examples",
    "points_at_this_daemon",
    "write_private",
    "login_agent",
    "AGENT_LABEL",
    "AGENT_LOG",
    "AGENT_PLIST",
    "MAC_CA",
    "MAC_TOKEN",
    "MANAGED_ALIAS",
    "MANAGED_HEADER",
    "agent_loaded",
    "agent_plist",
    "ensure_agent",
    "limactl_path",
    "remove_agent",
    "unload_agent",
    "check_rows",
    "check_skew_remedy",
    "client_side_rows",
    "daemon_version",
    "fetch_vm_file",
    "nested_marker",
    "nfq_binding_state",
    "skew_row",
    "virtiofsd_state",
    "client_links",
    "CLIENT_COMMANDS",
    "FALLBACK_BREW_BINS",
    "brewed_prefix",
    "client_link_answer",
    "client_link_path",
    "client_link_row",
    "client_sibling",
    "link_client_mac",
    "link_one_client",
    "remove_client_link",
    "remove_one_client_link",
    "dictation_prereqs",
    "DICTATION_FORMULAS",
    "SENTINEL",
    "SHIM_NAMES",
    "dictation_bin_dir",
    "dictation_row",
    "install_dictation",
    "missing_engines",
    "remove_dictation_shims",
    "main",
    "parse_args",
    "refuse_readonly_shape",
    "refuse_root",
    "run_setup",
    "shape_from_args",
    "uninstall_closing_line",
    "validate_shape",
]
