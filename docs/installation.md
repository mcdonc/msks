# Installation

msks ships as a Python distribution with everything inside: the client
(`msks`), the daemon (`msksd`), and the host setup tools this chapter
describes.

The wheel needs Python 3.14 or newer. A stock Debian, Fedora, or MacOs host
does not supply 3.14, so the installer provisions its own interpreter (see
below). The script needs `curl` and `tar` on the host. On MacOS, `brew` should
be installed. Beyond that, nothing needs installing first.

## Installation script on Debian or Fedora

Every release carries two bootstrap scripts, one per platform family.
The script is the whole installer: it fetches the release's artifacts,
verifies them, and runs the platform setup tool.

Debian-derived hosts (Debian, Ubuntu 24.04 or newer, Linux Mint 22
or newer):

```console
curl -LsSf https://github.com/mcdonc/msks/releases/latest/download/msks-setup-debian.sh | sudo sh
```

Fedora-derived hosts:

```console
curl -LsSf https://github.com/mcdonc/msks/releases/latest/download/msks-setup-fedora.sh | sudo sh
```

Run the command as the user the daemon will serve. That account is the
executing user throughout (the `SUDO_USER` under sudo): the `msks`
group grant, the `kvm` membership, and the login PATH block all land
on it.

What the script does, in order:

1. It downloads the release's checksum record (`SHASUMS`) and the
   platform wheel. Every artifact it fetches is verified against the
   record before use, and a checksum mismatch stops the install.
2. It downloads Cloud Hypervisor's static release binary, verified the
   same way, and installs it at `/usr/local/bin/cloud-hypervisor`. A
   `cloud-hypervisor` already on PATH stays untouched.
3. It provisions `uv` when the host holds none, then a uv-managed
   Python 3.14 under `/opt/msks/python`.
4. It builds a throwaway venv from the verified wheel and runs the
   platform setup tool from it as root, passing the verified wheel
   along. The throwaway venv is discarded when the tool exits. The
   tool lands the real install, `/opt/msks/venv`, from those exact
   bytes.

The trust profile is unchanged: shipped code over TLS plus pinned
checksums, and nothing stronger. The [by-hand
chapter](#the-same-install-by-hand) spells out every step.

Flags after `-s --` reach the tool:

```console
curl -LsSf https://github.com/mcdonc/msks/releases/latest/download/msks-setup-debian.sh | sudo sh -s -- --no-service
```

`--wheel <path>` installs a wheel in hand: only the wheel fetch is
skipped (the checksum record still downloads, for the VMM and uv
pins). `--uninstall` reverses the install (see [Uninstalling
msks](#uninstalling-msks)).

The three download bases answer to environment overrides for mirrors:
`MSKS_RELEASE_URL`, `MSKS_VMM_URL`, and `MSKS_UV_URL`.

The run is idempotent: re-run any time. Re-run after a util-linux
upgrade too (the wrapper keeps a copy of `setpriv`; see below).

![A successful run of msks-setup-debian-host](screens/msks-setup-debian-host.png)

You will need to log out and back in for `msksd doctor` to return
clean after the run.

## The apt repository (Debian trixie and Ubuntu 26.04)

Every release publishes a native package beside the wheels: a
`.deb` per architecture, `msks-<version>-amd64.deb` and
`msks-<version>-arm64.deb`. The package carries its own Python
3.14 under `/opt/msks`, the daemon's venv, the systemd unit, the
setuid host-share helper, and the pinned VMM, so one install
serves the whole host. The release workflow's container legs
prove the package before the release publishes it.

A Debian trixie or Ubuntu 26.04 host installs it through apt.
Import the repository's key first:

```console
curl -fsSL https://mcdonc.github.io/msks/msks-release-key.asc \
  | sudo gpg --dearmor -o /usr/share/keyrings/msks-archive-keyring.gpg
```

Then register the repository and install:

```console
echo "deb [signed-by=/usr/share/keyrings/msks-archive-keyring.gpg] https://github.com/mcdonc/msks/releases/latest/download ./" \
  | sudo tee /etc/apt/sources.list.d/msks.list
sudo apt update
sudo apt install msks
```

`apt update` verifies the repository's signature against the key
you imported. The install resolves the daemon's dependency
packages from your distribution's archive. The postinst then
configures the host through the same code the setup script runs:
the `msksd` account, the kernel settings, the `virtiofsd-as`
helper's privilege, and the systemd service, which starts before
the command returns. `apt upgrade` moves the host to the next
release: the payload is replaced and the daemon restarts.

The repository is flat over the release's own assets. The
`Packages` index, the signed `Release`, and the `.deb`s the index
names are all files of the release you registered, so
`releases/latest/download` always tracks the newest release.

To stay on one exact version, register the release's own URL
instead of `latest`:

```console
echo "deb [signed-by=/usr/share/keyrings/msks-archive-keyring.gpg] https://github.com/mcdonc/msks/releases/download/v0.16.3 ./" \
  | sudo tee /etc/apt/sources.list.d/msks.list
sudo apt update
sudo apt install msks=0.16.3
```

Each release's URL keeps serving that release's packages, so a
pinned host upgrades only when you edit the line. The [key
rotation runbook](development.md#the-apt-repository-signing-key)
lives in the development chapter.

## The dnf repository (Fedora 45 and Fedora 44)

Every release publishes the same native package for Fedora: an
`.rpm` per architecture, `msks-<version>-1.x86_64.rpm` and
`msks-<version>-1.aarch64.rpm`, built by the real rpm toolchain
inside a stock Fedora container and carrying the same payload
the `.deb` does. The release workflow's container legs prove the
package on stock Fedora 45 and Fedora 44 images before the
release publishes it.

A Fedora host installs it through dnf. Register the repository
and install:

```console
sudo tee /etc/yum.repos.d/msks.repo <<'EOF'
[msks]
name=msks (workspaces as cloud-hypervisor microvms)
baseurl=https://mcdonc.github.io/msks/dnf/stable/
repo_gpgcheck=1
gpgcheck=0
gpgkey=https://mcdonc.github.io/msks/msks-release-key.asc
enabled=1
EOF
sudo dnf install msks
```

The first `dnf install` asks to import the repository's key —
the same key the apt repository signs with — and every refresh
after that verifies the repository's `repomd.xml` signature
against it. The signed metadata pins every package digest, and
dnf checks the bytes it fetches against the digest, so the
packages carry no signature of their own. The metadata lives on
this site's Pages host; dnf fetches the packages themselves
from the release's own asset store, the same bytes the release
attaches. The install resolves the daemon's dependency packages
from Fedora's archive. The %post then configures the host
through the same code the setup script runs: the `msksd`
account, the kernel settings, the `virtiofsd-as` helper's
privilege, and the systemd service, which starts before the
command returns. `dnf upgrade` moves the host to the next
release: the payload is replaced and the daemon restarts.

To stay on one exact version, register the release's own tree
instead of `stable`:

```console
sudo sed -i 's|/dnf/stable/|/dnf/0.16.3/|' /etc/yum.repos.d/msks.repo
sudo dnf clean all
sudo dnf distro-sync msks
```

Each release's tree keeps serving that release's metadata, so a
pinned host upgrades only when you edit the line. The [key
rotation runbook](development.md#the-apt-repository-signing-key)
lives in the development chapter.

## NixOS hosts

A NixOS host installs from the flake at `github:mcdonc/msks`, not from
the bootstrap scripts. The [NixOS module](nixos.md) chapter documents
that install: what enabling does, the listeners, and every settings
area. Its [Seed images and storage](nixos.md#seed-images-and-storage)
section walks a fresh host to its first `msks create`: one image,
seeded from the flake, imported from the published channel, or picked
in the TUI.

The module runs on `x86_64-linux` and `aarch64-linux` hosts. The flake builds
every package for both systems, and the module's default package is that pinned
build for the host's system ([the package the module
runs](nixos.md#the-package-the-module-runs)). The guest images come in both
architectures ([Workspace images](images.md)).

The flake's checks key by system too. CI runs the module's evaluation
check on both architectures. The VM checks (`host` and `host-tcp`)
exist for both systems, and CI runs them on x86_64 runners. The `host`
check boots its workspace microvm over nested KVM, and the hosted
arm64 runners expose no `/dev/kvm`.

## What the setup lands

Each phase runs in order, and the first refusal stops the run with an
error. On Apple Silicon, everything except the msks client is
installed into a Lima virtual machine.

**The shared venv.** `/opt/msks/venv` holds the msks release matching
the tool's own version, and every later phase resolves against it: the
unit's `ExecStart`, the `/usr/local/bin` client links, and a second
user's bare `msks` all reach the same install. The venv runs on a
standalone CPython 3.14 provisioned by uv at `/opt/msks/python` (the
host needs no Python of its own). The run installs the release from
PyPI, or the wheel `--wheel` named. A wheel whose version disagrees
with the tool's refuses. A re-run with the same release and no
`--wheel` installs nothing, and a re-run with a newer tool refreshes
the wheel: that re-run is the upgrade story. Every file lands
world-readable, so the `msksd` account can traverse the whole chain.

**Packages.** The packages required by the server and the client.

**The capability wrapper.** `/usr/local/bin/msks-caps` is a
root-owned copy of util-linux `setpriv` carrying file capabilities
`cap_net_admin` and `cap_net_bind_service`. The daemon's per-VM taps
and nftables chains need `net_admin`. The egress stack's DHCP (port 67) and DNS (port 53) need `net_bind_service`. The wrapper raises both
caps ambient, so they flow to the daemon and every tool it execs. The
systemd unit grants the daemon its caps natively, so the wrapper
serves the dev daemon alone (see [Development
environment](development.md)). It lands root:`msks` mode 0750,
executable by root and the `msks` group's members. After installing it
the setup runs the wrapper and verifies the caps.

**The routing kernel.** `/etc/sysctl.d/msks-egress.conf` sets
`net.ipv4.ip_forward=1` at boot, and the value applies immediately:
route packets between the per-VM taps and the host uplink. The daemon
reads the sysctl at startup and refuses every egress workspace, with
the cause stated, while it reads 0. `/etc/modules-load.d/msks.conf`
loads the netfilter and tun modules at boot: the nftables machinery,
NAT, conntrack, the deny RST, and the interactive consent queue. A
module the kernel tree lacks draws a warning that states the kernel
package carrying it. Interactive egress consent needs its whole module
set, and the run's summary reports the verdict.

**`/dev/kvm`.** Access arrives through the `kvm` group. The daemon's
system unit carries `SupplementaryGroups=msks kvm`, so the daemon
account reaches the node through the unit itself. The setup also adds
the executing user to the group when missing, for hand-run daemons
(`msks-dev`, a bare `msksd`). The account picks the group up at the
next login. An already-running session keeps the old groups until it
starts anew.

**The login PATH.** The account that typed the command gains
`/usr/sbin` and `/sbin` on its login PATH: the setup appends a guarded
block to that account's `~/.profile`, idempotently, so a re-run never
duplicates it. Debian keeps `nft`, `conntrack`, and the e2fsprogs trio
in `/usr/sbin`, and a non-root login shell does not carry the
directory. The block means the operator's next login can type the
names the daemon execs. A daemon under the system unit finds the
directories on its own PATH (the system manager's default carries
them). A daemon started by hand inherits the session's PATH, so the
same login carries the fix to both shapes.

**The accounts and the shared socket.** The setup creates the `msksd`
system account: `nologin`, with `/var/lib/msksd` as its home. That
directory is the daemon's state directory: the unit's
`StateDirectory` creates it, and its `MSKSD_STATE_DIR` line points the
daemon at it. The setup also creates the `msks` access group.
Membership in `msks` is the deliberate grant that gates the shared
socket: the daemon binds `/run/msks/msksd.sock` and hands it to the
group, and a member connects with no token and no CA. The setup grants
the executing user the membership, so the single-user workstation
needs no further step. The membership applies at the next login.

**The daemon's config file.** A bare `msksd` reads
`/etc/msks/msksd.yaml`, beside the client's `/etc/msks/msks.yaml`.
The daemon never writes the file itself: the `msksd` account cannot
write `/etc/msks`, and a daemon that finds no file runs on
environment variables and defaults. The setup writes the file as a
commented template (every key shown with its built-in default),
root-owned and world-readable, so its location is discoverable. A
file already there is the operator's and stays as is on a re-run,
and `--uninstall` leaves it. Edit the file, then send `msksd` a
SIGHUP or restart the service.
The [Configuration](config.md) chapter has the key-by-key reference.

**The systemd system service.** On a host systemd manages, the setup
writes `/etc/systemd/system/msksd.service` and enables it. The unit
runs the daemon under the `msksd` account with
`SupplementaryGroups=msks kvm`, and its `ExecStart` is the venv's
`msksd` (`/opt/msks/venv/bin/msksd`). `AmbientCapabilities` carries
`cap_net_admin` and `cap_net_bind_service` natively, so the daemon
runs without the wrapper. `CapabilityBoundingSet` carries the same
two plus `cap_setgid`, `cap_setpcap`, and `cap_setuid`. The daemon
holds none of the three. The `virtiofsd-as` helper needs the three to
run a share as the workspace's owner. A setuid-root exec receives the
bounding set of the process that ran it, and the helper drops the
three before `virtiofsd` runs. The unit's bounding set is in place
for the helper the setup tools install. The unit
points the daemon at the shared socket
(`MSKSD_SOCKET=/run/msks/msksd.sock`, handed to the `msks` group) and
runs with `MSKSD_EGRESS_ENABLED=true` and the uplink interface the
setup detected. It restarts the daemon on failure, and it starts at
boot with no login. Before the unit lands, the setup verifies the
resolved `msksd` binary is readable and executable by the `msksd`
account. A venv behind a permission the account cannot cross (a 0700
home) refuses at install time with the cause stated.

**Cloud Hypervisor's static release binary.** So guest VMs can be
started. The bootstrap script lands it verified. The tool performs
its own download only when nothing carries the binary.

**The client links.** `/usr/local/bin/msks` and
`/usr/local/bin/msks-term-popup` are symlinks into the venv's bin
(`/opt/msks/venv/bin`). Every login shell carries `/usr/local/bin`,
so a bare `msks` answers for every user on the host with no profile
edits. A GUI-opened terminal window resolves the consent-terminal
launcher on its own PATH. A regular file or a live link to another
target at a path refuses by name: the run never clobbers what it did
not land. A dangling link re-points, stale by definition. `--uninstall`
removes both.

**The owner-exec helper.** The platform wheel bundles the
`virtiofsd-as` binary inside the package, so the venv carries it.
The setup copies that binary to
`/usr/local/libexec/msks/virtiofsd-as`, owned `root:msksd` with mode
4750: the setuid bit makes every exec of it privileged, and the
`msksd` group limits who can exec it. A cross-owner share execs its
virtiofsd through this helper as the workspace's owner. The copy is
a fresh one each run, because `pip install --upgrade` replaces the
site-packages file with a plain copy: the setuid bit belongs on a
path the package manager does not touch. A venv whose release
shipped no bundled binary (the pure wheel) leaves the helper
uninstalled, and the run's summary line says so.

The setup verifies the landed helper before it calls the install
done. It reads the file's mode and owner back. It walks the mount
table for a `nosuid` entry under the path, because a nosuid mount
makes the setuid bit dead text while the file still reads 4750. It
runs the helper's `--print-target`, and the answer must equal the
virtiofsd the daemon's settings resolve. That value is the
`virtiofsd` key in `msksd.yaml` over the default, and a helper
built against a different virtiofsd refuses at install time with
both paths named.

`--uninstall` removes the file, and the
directory leaves with it when nothing else holds it. The
[mounts chapter](mounts.md) documents the helper's contract.

The run ends with a summary: the venv, the wrapper and its caps, the
owner-exec helper, the account line, the sysctl, the modules file,
the tools' paths, `/dev/kvm`, the login PATH block, the client links,
the consent verdict, the detected uplink, and the service line.

## The same install by hand

The bootstrap script is a release asset, and running it means running
shipped code as root. An operator who prefers to read every step
first can run the same steps in an interactive root shell. The steps
below are the script's, spelled out. The platform tool at the end is
the same shipped code the script runs.

The example is Debian on x86-64. Fedora takes the Fedora tool's name
(`msks-setup-fedora-host`). An aarch64 host takes the
`manylinux_2_17_aarch64` wheel, the `-aarch64` VMM asset, and the
`aarch64` uv tarball.

Fetch the artifacts and verify them against the release's checksum
record:

```console
base=https://github.com/mcdonc/msks/releases/latest/download
curl -LsSf -o SHASUMS "$base/SHASUMS"
grep -E 'msks-.*manylinux_2_17_x86_64\.whl$' SHASUMS
```

The grep prints the wheel line (its filename carries the version).
Take the wheel and the VMM binary beside the record, then verify
them against it. The record pins the VMM release by checksum
(v54.0 when this was written): take the asset from that release's
own URL, not `latest`, or the bytes drift from the record the day
upstream cuts a newer one:

```console
curl -LsSf -o msks-<version>-py3-none-manylinux_2_17_x86_64.whl \
  "$base/msks-<version>-py3-none-manylinux_2_17_x86_64.whl"
curl -LsSf -o cloud-hypervisor-static \
  https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v54.0/cloud-hypervisor-static
sha256sum -c SHASUMS --ignore-missing
```

A host without `ca-certificates` fails the TLS verification above
(`apt install ca-certificates`). A checksum mismatch is a stop, not a
warning.

Install the VMM binary. The tool leaves a present binary alone, so
this step keeps the tool's own unverified download from firing:

```console
install -m 0755 cloud-hypervisor-static /usr/local/bin/cloud-hypervisor
/usr/local/bin/cloud-hypervisor --version
```

Provision uv (skip this block when the host holds a `uv` on PATH,
and use `uv` in place of `/tmp/uv/uv` below). The checksum record
pins the uv tarball the same way (0.9.7 when this was written):
fetch that tarball, not the astral installer, which puts its uv
outside the login PATH a root shell carries:

```console
curl -LsSf -o uv-x86_64-unknown-linux-gnu.tar.gz \
  https://github.com/astral-sh/uv/releases/download/0.9.7/uv-x86_64-unknown-linux-gnu.tar.gz
sha256sum -c SHASUMS --ignore-missing
mkdir -p /tmp/uv
tar -xzf uv-x86_64-unknown-linux-gnu.tar.gz -C /tmp/uv --strip-components=1
/tmp/uv/uv --version
```

Then the interpreter and the throwaway venv for the tool. The
interpreter parks under `/opt/msks/python`, the same directory the
tool's venv phase provisions into: the throwaway and the real install
share one interpreter and one download, and the interpreter survives
the throwaway:

```console
export UV_PYTHON_INSTALL_DIR=/opt/msks/python
export UV_PYTHON_PREFERENCE=only-managed
mkdir -p /opt/msks
chmod 0755 /opt/msks
umask 022
/tmp/uv/uv venv --python 3.14 /tmp/msks-tool
/tmp/uv/uv pip install --python /tmp/msks-tool/bin/python \
  ./msks-<version>-py3-none-manylinux_2_17_x86_64.whl
```

Run the tool from the throwaway, passing the wheel in hand so the
install under `/opt/msks/venv` holds the exact bytes verified above:

```console
/tmp/msks-tool/bin/msks-setup-debian-host \
  --wheel ./msks-<version>-py3-none-manylinux_2_17_x86_64.whl
rm -rf /tmp/msks-tool
```

The tool's own phases are the inventory above: the venv, the packages,
the accounts, the wrapper, the kernel settings, the unit, the client
links. What each phase lands stays in the [what the setup
lands](#what-the-setup-lands) section.

## macOS on Apple Silicon hosts

The macOS install keeps its user-run shape: the daemon already runs
inside a Lima VM with vz as the host boundary, so it holds no host
privilege to tighten. `msks-setup-macos-host` installs the Lima
virtual machine system (via Brew), and runs msksd within a Lima VM.
The msks client runs on the Mac itself. The installer is expected to
work on M3 and newer Macs (it refuses older Apple Silicon hosts by
name).

Install Homebrew ([brew.sh](https://brew.sh)) before the run.
The tool installs Lima and the dictation engines through brew. A
Mac without brew stops the run with the message `brew is not on
PATH`. Install `uv` (from Brew or
[astral.sh](https://docs.astral.sh/uv/)), then run the tool through
it. The tool provisions its own Python 3.14:

```console
uvx --python 3.14 --from msks msks-setup-macos-host
```

The tool creates `/opt/msks` through one sudo step (`/opt` is
root-owned ground on macOS) and lands the shared host install there:
`/opt/msks/venv` with the msks release matching the tool's version,
and the uv-managed 3.14 beside it. The brew-prefix client links
point into that venv, so every account's bare `msks` resolves the
same shared install. `--wheel <path>` (a wheel in hand) and
`--uninstall` carry the Linux tools' vocabulary. `--uninstall`
removes the tree's contents as the installing user, then the
emptied `/opt/msks` root through one sudo step.

The run also writes the client config, `~/.config/msks/msks.yaml`,
with a daemon alias that points a bare `msks` at the VM. The
run's last line names that file. An existing file stays as it
is. The one file written over is the first-run template the
client generates on its first run. That placeholder is the
client's own file, not the operator's edits: every line is a
comment and nothing is set (#1477).
When the kept file does not reach this daemon, the run prints
the `MSKSC_URL`, `MSKSC_TOKEN`, and `MSKSC_CAFILE` exports beside
the alias entry to paste into the file. Each export overrides its
key in the file for every command but `msks --daemon`. Paste the
exports only into a shell that needs them. When the shell already
carries `MSKSC_URL`, `MSKSC_TOKEN`, `MSKSC_CAFILE`, or
`MSKSC_SOCKET`, the last line lists the variables, because each
one overrides the file in that shell.

The msksd VM that `msks-setup-macos-host` creates from the shipped
Lima template is the host that shares Mac folders into workspaces.
The VM mounts them under its reserved prefix and forwards each
attached share to the workspace that asked for it; see the [mounts
chapter's macOS section](mounts.md#shares-on-a-macos-host).

### The two macOS install shapes

The CLI tool's install and the app's are two shapes over one
VM. The CLI tool creates `/opt/msks` (one sudo step) with the
shared venv the brew-prefix links resolve through. Every
account's bare `msks` runs the same install. The app never
creates `/opt/msks`: its client is the bundle's own, its
state root is `~/Library/Application Support/msks/`, and the
optional terminal command (#1458) is a shim into
`~/.local/bin` that execs the app's own entry point. An
existing `/opt/msks` install is left alone by the app. Both
shapes share the same `~/.config/msks/msks.yaml` and the same
`~/.lima/msksd` VM. The app's own install steps are [the macOS
app chapter](macos-app.md).

### The app's login item

The app keeps the VM coming back after a reboot. The
onboarding's login-item row writes a LaunchAgent at
`~/Library/LaunchAgents/com.msks.msksd-vm.plist`. launchd runs
it at every login. The agent starts the VM through the app: it
launches the app with `--start-vm`, and the app's start arm
runs the bundled `limactl start` without opening a window. The
process exits when the command does.

The plist holds no path to the app. The agent asks
LaunchServices to resolve the app by its bundle identifier, so
dragging `msks.app` out of `/Applications`, or renaming it,
leaves the login boot working. The start arm finds its own
bundled `limactl` at run time, wherever the app was dragged.

A first launch opened straight from the download can run from
the temporary read-only location macOS makes for a quarantined
app. That location dies with the process, so the app records
it nowhere. The login item needs no change for this: its plist
holds no path. The terminal command lands its shims only when
the app runs from a persistent location. A first run from the
temporary location tells you to move the app and run the setup
again. The connection picker's **Set up this Mac…** entry
re-opens the flow.

Every login start writes a record to
`~/Library/Logs/msksd-vm-agent.log`. That file is where a
silent failure becomes readable: an app dragged to the Trash,
for example, leaves the login agent failing with a named
error there.

### Updating the VM's daemon from the app

The app keeps the VM's daemon at the app's own version. The
connection picker's button carries the version-skew marker
while the two differ, and the Settings tab's row shows both
versions. When the app is the newer side and the window's
connection is the managed VM's daemon, the row carries the
**Update daemon…** button. A window re-dialed to another daemon
holds no button. Dial the managed alias to update this VM.

The button opens a confirmation window: it shows both versions,
the running workspaces that stop for the update, and the wheel
the app carries that the update installs. **Update** runs the
same bootstrap the first run ran, through the app's own
bundled `limactl`: the carried wheel copied into the VM, the
daemon's unit restarted. A row per step shows the commands'
streamed output. The update never consults PyPI: the
wheel it installs is the one in the app's bundle, at the app's
version.

The running workspaces stop when the daemon's unit restarts,
and the update starts them again when it finishes. A workspace
whose start refuses is shown in the window and stays stopped.
Start it from the workspaces list.

Closing the window mid-update stops the running command. The
update records the workspaces it read ahead before anything
stops, and the record shrinks as each start lands. Opening the
window again re-runs the idempotent steps and starts the
workspaces a close left behind.

A daemon newer than the app shows the direction's words and no
**Update** button: the update never downgrades the daemon. When
the app itself is behind, a newer app release brings the pair
level again.

### Updating the app from the app

The app checks for its own updates the same way it checks the
version pair: on launch, and from the Settings tab's **Check
for updates…** button. The check reads the latest release from
GitHub, off the window's thread, and sends nothing but the one
request. The Settings tab's row under the version pair carries
the answer. A Mac that is offline or rate-limited reads `the
check was unavailable` there, and the window opens normally.

While a newer release stands, a banner shows above the
workspace list: `msks <version> is available`. Its **Download**
button fetches the release's app zip into your `~/Downloads`
folder under a progress bar with Cancel and reveals it in
Finder. Drag it over the old `msks.app` in `/Applications`.
The new bundle shows Gatekeeper's wall once, the same
Open-once step as the first install: every build carries a
fresh ad-hoc signature. The login item and the terminal
command keep working across the swap, the way the [app
chapter](macos-app.md#updating-the-app) documents.

The dismiss glyph hides the banner. **Check for updates…**
brings it back when the answer is newer again.

### What the macOS app's first run downloads

The macOS app bundle carries its own client, `limactl`, and the
daemon's wheel. Nothing in the app's flow needs Homebrew or a
shell. The app's first run still downloads the Debian disk image
the msksd VM boots; the template pins that image. Every workspace
created afterwards boots its own image. Those images ship Claude
Code under Anthropic's commercial terms, the pi coding agent under
MIT, and herdr under Apache-2.0. The [images
chapter](images.md) lists what they carry in full.

### Sizing the msksd Lima VM

The VM starts at the template's sizing — 4 CPUs, 8 GiB of memory, a
60 GiB disk — and the sizing flags change it at creation and on every
re-run:

```sh
uvx --python 3.14 --from msks msks-setup-macos-host --cpus 8 --memory 16 --disk 200
```

A changed value stops the VM, edits its instance, and starts it again:
running workspaces stop with the VM, and each starts again with
`msks start`. Equal values change nothing, so the command is safe to
re-run in scripts. The disk only grows: a smaller value refuses,
stating both sizes. Reclaim space with `msks storage` instead. The
disk is sparse, so it fills on demand up to the size you set. The
floors are 2 CPUs, 4 GiB of memory, and 20 GiB of disk: the VM must
hold the daemon and a workspace.

When the VM's disk runs low, the daemon's storage warning and the 507
refusal point at the same grow command. The fix is one re-run away.

### Removing the app's install from a Mac

The Settings page carries a **Remove msks from this Mac…** button. It
opens a window that lists every piece the app created before it
deletes anything: the msksd VM, the login item, the app's files under
`~/Library/Application Support/msks/`, and the terminal command's two
shims at `~/.local/bin`.

The window lists each piece with its path and size. The VM row says
what its removal means: the delete takes `~/.lima/msksd/` and every
workspace's disk with it, so the workspace files under the VM's home
are lost. You must type the VM's name, `msksd`, before the Remove
button works.

A checkbox offers the client config under `~/.config/msks/`
(`msks.yaml`, the CA, and the token). It stands off by default,
because the `msks` command on this Mac may still use it. With the
checkbox on, the three files go and the directory goes with them when
it holds nothing else. A file the app never wrote stays, and the row
shows it.

Each removal is a row with its result. A row that fails shows its
piece and the run continues; the closing summary lists what remains
to remove by hand. A bootout with no agent loaded never fails the
login item's row. The row skips when no login item stands at all.
Closing the window mid-removal stops the running command; the action
is safe to open again.

Three things stay on purpose. `/opt/msks` and the brew-prefix links
of an earlier CLI install belong to the shell install;
`msks-setup-macos-host --uninstall` removes them. A foreign
`~/.local/bin/msks` stays with its bytes whole. And `msks.app` itself
stays: drag it to the Trash to finish. The workspaces' mounted
folders under your home keep their files, untouched by any of this.

## Linux on Mac Hardware

It doesn't work on Asahi. An Apple Silicon host whose kernel runs KVM
in NV mode does not yet deliver guest interrupts
([#649](https://github.com/mcdonc/msks/issues/649)): a workspace
starts and its kernel boots deep into first boot, then stalls before
ssh answers.

## Uninstalling msks

The bootstrap script reaches the tool's uninstall arm:

```console
curl -LsSf https://github.com/mcdonc/msks/releases/latest/download/msks-setup-debian.sh | sudo sh -s -- --uninstall
```

The uninstall reverses the run. It stops and disables the `msksd`
system service and removes its unit file and its enablement symlink.
The stop lets the daemon finish its shutdown cycle, workspaces
included. It removes the `msksd` account and the `msks` group (the
executing user's grant leaves with them, and the summary prints the
restore line: `adduser` on Debian, `usermod -aG` on Fedora). It
removes the whole `/opt/msks`
tree: the venv, the provisioned Python, the bootstrap uv, the bundled
owner-exec helper, and the client links that pointed into it. It
removes the two `/etc` files the run landed and removes the
capability wrapper. It takes
the executing user out of the `kvm` group (the tool keeps no record
of which run added a membership, so any member leaves). It strips the
PATH block from `~/.profile` and removes the cloud-hypervisor binary.
Kernel modules already loaded stay loaded until the next reboot.

`/var/lib/msksd` stays: the VM overlays, images, and secrets there
survive the uninstall by design. The summary prints the kept
directory and its size. `/etc/msks/msksd.yaml` stays too: the tool
cannot tell its own template from your edits. Removing both stays a
by-hand act:

```console
sudo rm -rf /var/lib/msksd
sudo rm -f /etc/msks/msksd.yaml
```

A reinstall creates the `msksd` account again with the next free
system uid. When that uid differs from the one that owned the kept
tree, repair the ownership before the daemon starts
(`chown -R msksd:msksd /var/lib/msksd`). The uninstall summary prints
the same
command.

After the sysctl file leaves, `sysctl --system` re-applies every
remaining sysctl.d file, the same set a boot applies. A second owner
that wrote its own forwarding file keeps its setting. A live-only
forwarder the tool never saw keeps its value too. On a host where no
remaining file sets `net.ipv4.ip_forward`, the live value the setup
run set stays on until the next reboot. The summary prints
`sysctl -w net.ipv4.ip_forward=0` for the operator who wants it off
immediately.

The packages the run installed stay installed: they are shared
packages, and other software on the host may use them. The uninstall
summary prints the ones whose probes answer present, with a
copy-paste `apt-get remove --purge ...` line. You can remove the ones
nothing else needs yourself.

The uninstall run is idempotent the same way: a piece already gone is
a line in the summary, not an error. The first real refusal stops the
run (the setup run's rule). `--no-service` holds its meaning: the
unit is left alone, every other piece still leaves.

### The clean cut for an existing install

An install from the user-unit era holds its state under a user's home
(`~/.local/state/msksd`). The system-unit install does not read that
directory: it holds its state under `/var/lib/msksd`. Stop and remove
the old unit, remove the old tool install, and run the one command.
The home state directory stays behind. Remove it yourself when
nothing needs it. The state directory does not move.

## The host doctor

The [host doctor](doctor.md) chapter documents the `msksd doctor`
command that can diagnose installation issues.

## The alternative paths

**A development host** (this repository's checkout) runs the daemon
through Nix and devenv. The [Development environment](development.md)
chapter owns that path. A Mac developing from a checkout has its own
chapter: [Developing on a macOS
host](development.md#developing-on-a-macos-host).
