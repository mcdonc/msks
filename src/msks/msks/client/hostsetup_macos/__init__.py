"""``msks.client.hostsetup_macos``: the macOS host-setup phases.

The package moved here from the server's tree (#1457): the
phases are a host-side installer — the GUI's onboarding window
drives them in-process, and the CLI entry
(:mod:`msks.server.hostsetup_macos.entry`) composes the same
callables — while the doctor rows and the CLI's own phases (the
``/opt/msks`` venv, the brew-prefix links, the dictation
engines) stayed server-side over the daemon's own vocabulary.
The seam is the same #1455 one: each phase a callable over one
:class:`Runner` (the subprocess seam: limactl — PATH's own or
the app's bundled absolute path, #1456 — brew, uv, sudo,
launchctl's load steps, and the in-VM ``limactl shell``),
answering a :class:`PhaseResult` (outcome, lines, remedy,
commands, the payload later phases read). Brew and sudo are
caller-chosen: the CLI's caller brews and takes the privileged
step; the app's caller brings its own bundled limactl, never
brews, and never escalates.

The phases this package holds — the app's onboarding rows
(#1457), which the CLI's run composes beside its own:

1. **The host check** — Apple Silicon (the guest images are
   aarch64 and nested virtualization is the Apple Virtualization
   framework) and a Lima at the template's floor (2.2.1). A Lima
   the Mac does not carry installs through brew only when the
   caller says brew is the path (the CLI's flow, #699); the
   app's caller never does — it brings the bundled limactl
   (#1456).
2. **The msksd VM** — created from the template that ships in
   the wheel (``hostsetup_macos/assets/msksd-vm.yaml``, #671:
   vz, nested virtualization, the invoking user's home mounted
   under the reserved ``/mnt/msks`` prefix) with the daemon's
   port forward appended. The sizing flags render over the
   template's own three lines at creation and re-apply on every
   rerun; the disk only grows. A run without ``--port`` talks
   through the forward the existing VM already carries (#699).
3. **The in-VM bootstrap** — the daemon's Debian tool set, the
   pinned cloud-hypervisor static release, the wheel installed
   into /opt/msks (the PyPI release matching this tool's
   version, or the wheel in hand — the app's bundle carries its
   own), the daemon's config written, and a systemd unit that
   starts msksd at boot.
4. **The verify pass** — the daemon's TLS listener answers
   through the forward; the CA and the bootstrap token come back
   out, the chain proven against the fetched CA before anything
   is written (#733).
5. **The client config** — the CA, the token, and the managed
   ``msks.yaml`` alias under ``~/.config/msks``.
6. **The login agent** — the LaunchAgent that starts the VM at
   login, its plist naming the caller's program: ``open`` over
   the bundle's identifier when the app drives the flow
   (#1459), the limactl the runner runs otherwise.

Every phase is idempotent: re-run any time; a rerun preserves
the token, the CA, and the daemon's state. The package root
re-exports the phase surface (this module is a declared facade
in ``import-graph.toml``: ``base``'s seam vocabulary sits at the
fan-in ceiling, and the server-side CLI modules and the GUI's
onboarding window import the names through the root they already
reach). The app's caller — the flow the onboarding window drives
— lives in :mod:`.appflow`.
"""

import os as os
import shutil as shutil
import socket as socket
import ssl as ssl
import subprocess as subprocess
import sys as sys
import time as time
from pathlib import Path as Path

from ..config import default_config_path as default_config_path
from . import (
    agent,
    base,
    clientconfig,
    hostcheck,
    shims,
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
    START_VM,
    agent_loaded,
    agent_plist,
    bundle_identifier,
    ensure_agent,
    limactl_path,
    login_agent,
    login_program,
    open_program,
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
    SetupCancelled,
    Tell,
    app_support_root,
    demand,
    fetch_vm_file,
    phase_done,
    phase_failed,
    phase_skipped,
    say,
    tell_or_say,
)
from .bootstrap import (
    bootstrap,
    bootstrap_script,
    bootstrap_vm,
    refuse_dev_build,
    vm_version,
)
from .clientconfig import (
    alias_entry,
    alias_stanza,
    client_config_body,
    client_config_row,
    config_is_the_dial,
    dial_line,
    ensure_client_config,
    existing_config_status,
    exported_connection_settings,
    identity_examples,
    write_private,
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
from .shims import (
    LOCAL_BIN,
    SENTINEL,
    SHIM_COMMANDS,
    TRANSLOCATION_MARK,
    cli_link,
    local_bin_on_path,
    path_line,
    translocated,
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
    resolved_port,
    vm_create,
    vm_entry,
    vm_image,
)

#: The package's own modules, the patch walker's list (#1455's
#: suite patches a name on every submodule that carries it;
#: the phase names shadow two module names, so the walker's
#: entries take the aliases). :mod:`.startvm` stays out: the
#: launcher execs it as ``python -m`` (#1459, the
#: :mod:`msks.client.term_popup` shape), and a package-import
#: would double-execute it under ``-m`` — the runpy warning
#: every login boot would read.
SUBMODULES = (
    base,
    hostcheck,
    vm,
    bootstrap_module,
    verify_module,
    clientconfig,
    agent,
    shims,
)

__all__ = [
    "AGENT_LABEL",
    "AGENT_LOG",
    "AGENT_PLIST",
    "app_support_root",
    "CH_SHA256",
    "CH_URL",
    "Command",
    "LIMA_FLOOR",
    "MAC_CA",
    "MAC_TOKEN",
    "MANAGED_ALIAS",
    "MANAGED_HEADER",
    "MacSetupError",
    "Outcome",
    "PORT",
    "PhaseResult",
    "LOCAL_BIN",
    "Runner",
    "SENTINEL",
    "SHAPE_FLOORS",
    "SHIM_COMMANDS",
    "SetupCancelled",
    "START_VM",
    "TOOL",
    "TRANSLOCATION_MARK",
    "Tell",
    "VM_CONF",
    "VM_NAME",
    "VM_PACKAGES",
    "VM_PORT",
    "VM_PREFIX",
    "VM_STATE",
    "VM_UNIT",
    "agent",
    "agent_loaded",
    "agent_plist",
    "alias_entry",
    "alias_stanza",
    "adopted_port",
    "apply_shape",
    "base",
    "bootstrap",
    "bootstrap_script",
    "bootstrap_vm",
    "bundle_identifier",
    "check_chip_class",
    "check_host",
    "client_config",
    "client_config_body",
    "client_config_row",
    "client_preset",
    "clientconfig",
    "config_is_the_dial",
    "create_vm",
    "demand",
    "dial_line",
    "delete_vm",
    "edit_command",
    "ensure_agent",
    "ensure_client_config",
    "ensure_vm",
    "existing_config_status",
    "exported_connection_settings",
    "fetch_vm_file",
    "forward_host_port",
    "host_check",
    "hostcheck",
    "identity_examples",
    "install_lima",
    "instance_shape",
    "instance_yaml",
    "lima_after_install",
    "lima_version_output",
    "lima_version_tuple",
    "limactl_path",
    "listing_entries",
    "Lines",
    "login_agent",
    "login_program",
    "open_program",
    "phase_done",
    "phase_failed",
    "phase_skipped",
    "planned_changes",
    "refuse_dev_build",
    "remove_agent",
    "require_lima",
    "resolved_port",
    "cli_link",
    "local_bin_on_path",
    "path_line",
    "say",
    "shims",
    "tell_or_say",
    "translocated",
    "verify",
    "verify_chain",
    "verify_daemon",
    "vm",
    "vm_create",
    "vm_entry",
    "vm_image",
    "unload_agent",
    "vm_version",
    "write_private",
]
