"""The host-setup vocabulary (#1457): the names, pins, and
shared refusal the host-setup tools and the daemon agree on.

The macOS host setup lives in the client's package
(:mod:`msks.client.hostsetup_macos` — the GUI's onboarding
window and the CLI entry both drive it), and the Linux tools
live in the server's; both sides land and fetch the same
files, so the paths and pins they share live here, below both,
where each side imports them from the module that defines them
— the written and fetched paths cannot drift from the read
ones.

- ``DEFAULT_CONFIG_PATH`` — the one path a bare ``msksd`` reads
  (#1227): the setup lands the template there, the daemon's
  serve entry warns at its absence, and the in-VM bootstrap
  writes it.
- ``CA_CERT`` — the CA's file name in the daemon's state dir:
  the daemon writes it on first serve, and the verify pass
  fetches it out of the VM through the forward it answers on.
- ``UV_PIN`` — the uv release every setup installs (the host
  venv's bootstrap uv, the in-VM bootstrap's tool): one pin,
  one tool.
- :func:`refuse_dev_build` — the shared refusal a development
  build lands (#704): the three setup tools converge on the
  wording, each through its own error class.
"""

from __future__ import annotations

from .version import __version__

#: The daemon's config file, the one path a bare ``msksd`` reads
#: (#1227): the environment layer's default when it names no
#: ``MSKSD_CONFIG``. The setup tools land the commented template
#: there; the daemon never writes it itself.
DEFAULT_CONFIG_PATH = "/etc/msks/msksd.yaml"

#: The CA's file name in the daemon's state dir: written on the
#: daemon's first serve, fetched out of the VM by the verify
#: pass, and pinned client-side as the preset's CAFILE.
CA_CERT = "msks-ca.pem"

#: The uv release the setups install when the host or the VM
#: holds no uv binary — the same pin everywhere (the host venv's
#: bootstrap uv, the in-VM bootstrap's tool), so the interpreter
#: provisioning underneath cannot drift between them.
UV_PIN = "0.9.7"


def tool_version() -> str:
    """The release this build carries — the refusal's own read
    (the suite patches it to a dev word), the same seam shape the
    tools' own versions take."""
    return __version__


def refuse_dev_build(wheel: str | None, error: type[Exception]) -> None:
    """A development build has no release to install (#704's
    shape): the PyPI path resolves ``msks==`` the dev number to
    nothing, and falling back to the same-numbered released wheel
    silently installs code that predates the tool running it. The
    refusal names the flag; the caller passes its own error
    class, the three setup tools' one shape."""
    if wheel is None and ".dev" in tool_version():
        raise error(
            f"this tool is a development build ({tool_version()}); the "
            "venv installs a release from PyPI or a wheel in hand — "
            "build one (uv build) and pass --wheel"
        )
