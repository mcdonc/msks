# Installation

msks ships as a Python distribution with everything inside: the client
(`msks`), the daemon (`msksd`), the consent-decider terminal
(`msks-term-popup`), and the host setup tools this chapter describes
(`msks-setup-debian-host`, `msks-setup-fedora-host`, and
`msks-setup-macos-host`).

The wheel needs Python 3.14 or newer. A stock Debian or Fedora host
holds no 3.14, so the installer provisions its own interpreter (see
below). The script needs `curl` and `tar` on the host. Beyond that,
nothing needs installing first.

## The one-command install

Every release carries two bootstrap scripts, one per platform family.
The script is the whole installer: it fetches the release's artifacts,
verifies them, and runs the platform setup tool.

A NixOS host installs from the flake instead. The [NixOS hosts](#nixos-hosts)
section below describes that install.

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

## NixOS hosts

A NixOS host gets the whole install from the flake at
`github:mcdonc/msks`. Add the flake as an input, import the module, and
enable the service:

```nix
{
  inputs.msks.url = "github:mcdonc/msks";

  outputs = { self, nixpkgs, msks }: {
    nixosConfigurations.myhost = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        msks.nixosModules.msks
        {
          services.msksd.enable = true;
        }
      ];
    };
  };
}
```

A bare `services.msksd.enable = true` serves the daemon's API on a
unix socket at `/run/msks/msksd.sock`, shared with the `msks` group.
It is the listener `msks-setup-debian` and `msks-setup-fedora` give
their local users. Peer credentials identify each local user, so a
member runs `msks` with no token and no CA file, and the daemon
attributes each member's workspaces to that member. A local user is
the one who sets nothing, so the socket is the module's default. A
client on another host needs the TCP listener (HTTPS with TLS and
bearer tokens), which comes with `services.msksd.tcp.enable = true`.
See [The TCP listener for remote clients](#the-tcp-listener-for-remote-clients).

Egress is on by default, and the unit finds its uplink itself. At each
start it reads the host's default-route interface (`ip route show
default`) and hands it to the daemon as `MSKSD_EGRESS_UPLINK`. A
default route that moves between boots needs no change in the config.
Set `services.msksd.egress.uplink` to a name when the default route is
not the interface to NAT behind. A start that finds no default route
fails, and the journal says to set the option; the unit retries until a
route appears. A route that moves while the daemon runs needs a
restart.

The module has two halves, the way NixOS splits `programs.ssh` from
`services.openssh`: `services.msksd` is the daemon, and `programs.msks`
is the client on the host. Importing the module alone installs
nothing. The daemon's host configuration applies when
`services.msksd.enable` is set, and the client's when
`programs.msks.enable` is set, which the daemon turns on by default.

Setting `services.msksd.enable = true` does five things:

- **The binaries on PATH.** The msks console scripts (`msks`, `msksd`,
  `msks-term-popup`, the `msks-setup-*` tools) go on the system PATH for
  every user of the host. They are the same derivation the service unit
  runs.
- **The service.** `msksd.service` starts at boot as the dedicated
  `msksd` system user. The user reaches `/dev/kvm` through the `kvm`
  group.
- **The socket listener, and the access group.** The daemon serves
  its API at `/run/msks/msksd.sock`, authenticating each client by
  its peer credential. The module creates the `msks` access group,
  shares the socket with it, and `services.msksd.operators` names
  the accounts that join it.
- **The settings files, and the client.** The module generates
  `msksd.yaml` into the nix store at build time, with every tool path
  pointing into the store. The one exception is `virtiofsd_as`, the
  host-share helper, which points at the setuid wrapper the module
  installs under `/run/wrappers/bin` (see [Host
  shares](nixos.md#host-shares)). It also turns `programs.msks` on: the
  host's client config at `/etc/msks/msks.yaml`, the system file every
  `msks` on the host reads under the user's own
  `~/.config/msks/msks.yaml`. Both files
  take more keys through `services.msksd.settings` and
  `programs.msks.settings`. See [Every daemon key, and the host's client
  config](#every-daemon-key-and-the-hosts-client-config).
- **The egress stack.** With egress enabled the unit carries ambient
  `CAP_NET_ADMIN` and `CAP_NET_BIND_SERVICE`, loads the tun and nftables
  kernel modules, sets `net.ipv4.ip_forward = 1`, and resolves the
  uplink at each start (see `egress.uplink` above). With
  `egress.enable = false` the egress capability and the kernel modules
  stay off, and a workspace boots without a NIC.

Secrets stay out of the module's settings. A host that serves TCP
points `services.msksd.environmentFile` at a plain file path such as
`/etc/msks/env`. The TCP listener's clients need
`MSKSD_BOOTSTRAP_TOKEN` in that file, which seeds the first API
credential. A socket-only host with the default settings needs no
environment file. The unit keeps restarting until the file exists.
A store path here would copy the secret into the world-readable
store.

### The package the module runs

The default `services.msksd.package` builds the msks wheel against the
host's own nixpkgs. That nixpkgs must carry `python314` (nixos-26.05
does). The build applies the flake's certifi overlay across that python
set, and the closure compiles on the host the first time. To run the
flake's own build instead, pin the package:

```nix
services.msksd.package = msks.packages.x86_64-linux.msksd;
```

The pinned build comes from the flake's nixpkgs revision. Under the
daemon, `programs.msks.package` defaults to `services.msksd.package`,
so the pin above covers the PATH binaries too, and the unit and the
PATH stay one derivation. Pinning `programs.msks.package` alone
changes only the PATH binaries. A host that runs the client alone pins
`programs.msks.package` the same way.

### Connecting the client

The daemon's API listens on the unix socket `/run/msks/msksd.sock` by
default. Peer-credential authentication identifies each client, so a
connection needs neither a token nor a TLS certificate. The host's
client config carries that path, so a bare `msks` on the host needs
no variable. Access is the `msks` group, the access group
`msks-setup-debian` and `msks-setup-fedora` create too. List the
accounts that run `msks` on the host:

```nix
services.msksd.operators = [ "alice" ];  # the accounts that run msks here
```

The module adds each account in `services.msksd.operators` to the
group. The membership is a line in `/etc/group`, so an account the host
seeded outside its NixOS config (`users.mutableUsers`) joins with its
shell and password untouched. `users.users.<name>.extraGroups = [ "msks" ]`
makes the same grant for an account the config declares. A session picks
the membership up at its next login: a shell that was already open,
such as a terminal tab from before the switch, keeps the groups it
started with, and its `msks` answers `daemon down — retrying` until the
session is opened again.

The unit owns `/run/msks` through its `RuntimeDirectory`. The module
adds the `msks` group to the unit's `SupplementaryGroups`, and the
daemon moves the socket file into it at bind (mode 0660). The peer
policy passes the daemon's own uid and the group's members. Every
other account is refused at connect. A host that turns on the TCP
listener gives those accounts the token path instead. Under the
socket each member's workspaces are their own: `msks ls` shows a
member the workspaces that member created. Root sees every
workspace once it joins the group or holds a token. The
[API](api.md#ownership-and-addressing) chapter describes the model.

### The TCP listener for remote clients

A client on another host needs the TCP listener, HTTPS + WSS with
TLS and bearer tokens. Turn it on beside the socket:

```nix
services.msksd.tcp.enable = true;
```

A remote client exports three variables:

```bash
export MSKSC_URL=https://hv-1.example.com:8660
export MSKSC_TOKEN=<a bearer token minted from the bootstrap token>
export MSKSC_CAFILE=hv-1-ca.pem
```

The `environmentFile` from the secrets paragraph carries
`MSKSD_BOOTSTRAP_TOKEN`, which seeds the first API credential, and
clients use tokens minted from it. The daemon writes `msks-ca.pem`
into its state directory on first serve (`/var/lib/msksd` under the
module). Copy it to the client host. The daemon's TLS certificate
covers exactly the address in `listenAddress`. A remote client
verifies that name, and the hostname it connects to must match it.
The [client environment](cli.md#client-environment) table documents
each variable, and the [API](api.md) chapter documents token minting
past the bootstrap credential.

With TCP on, the host's own client file still carries the socket
alone, so a same-host member keeps connecting with no token. A user
who wants the TCP listener sets `url`, `token_file`, and `cafile`
(`/var/lib/msksd/msks-ca.pem`, readable by every user) in their own
`~/.config/msks/msks.yaml`. See [Every daemon key, and the host's
client config](#every-daemon-key-and-the-hosts-client-config).

The listener must be reachable and its certificate must verify. Set
`listenAddress` to the host's own name and `openFirewall = true`:

```nix
services.msksd.listenAddress = "hv-1.example.com";
services.msksd.openFirewall = true;
```

A wildcard address (`0.0.0.0`, `::`) serves every interface, and the
host's own client still verifies it. A remote client cannot: the
certificate covers the wildcard spelling alone, so set the host's
name. The name must resolve to the host's public address (a DNS
alias, or an address on one of its interfaces). NixOS maps the
machine's own `hostName` to loopback, so that name serves nothing
off the host.

That other host, when it runs NixOS, uses the module as a client alone:
`programs.msks.enable` with the daemon's address, its CA file, and the
token's file in `programs.msks.settings`, and no daemon:

```nix
programs.msks.enable = true;
programs.msks.settings = {
  url = "https://hv-1.example.com:8660";
  cafile = "/etc/msks/hv-1-ca.pem";
  token_file = "/etc/msks/token";
};
```

Copy the daemon's `msks-ca.pem` to `/etc/msks/hv-1-ca.pem` (the daemon
writes it to its state directory on first serve). The token file must
be readable by every `msks` user on that host.

### Every daemon key, and the host's client config

The module writes two config files from Nix values: the daemon's
`msksd.yaml`, and the host's client config `/etc/msks/msks.yaml`. Each
settings layer takes the keys of the file it writes, spelled as the file
spells them: `state_dir`, `seed_images`, `url`, `token_file`.

`services.msksd.settings` holds the `msksd.yaml` keys the module
does not generate. Every key in the [Configuration](config.md) chapter
passes. Lists and mappings pass too:

```nix
services.msksd.settings = {
  seed_images = [ "/var/lib/msksd/seeds/debian-trixie.tar" ];
  egress_dns_upstream = "1.1.1.1";
  llm_models = [
    { model_name = "gpt-4o"; litellm_params.model = "openai/gpt-4o"; }
  ];
};
```

A key the module generates fails evaluation when set here:
`state_dir`, `host`, `port`, `socket`, `socket_group`, `cloud_hypervisor`,
the two egress keys, and the tool paths. For a key with a first-class
option, the error gives the option to set instead: `port` is
`services.msksd.port`, `host` is `services.msksd.listenAddress`, and so
on. The tool paths have no option: the module pins them to the host's
packages, and `virtiofsd_as` to the wrapper it installs. The generated
file is world-readable in the store. Pass
secrets through `services.msksd.environmentFile`, and spell file paths
as strings: a Nix path value such as `./cert.pem` copies the file into
the store.

`programs.msks.settings` holds the host's client config, and
`programs.msks.enable` turns the client on: the binaries on PATH and
`/etc/msks/msks.yaml`, the system file every `msks` on the host reads
under the user's own `~/.config/msks/msks.yaml`. A user's file
overrides the system file key by key, and no variable is needed for
it. A daemon host turns the client on by default and fills the
listener in: `socket`, the default listener, shared with the `msks`
group. A host that sets `socket.group = null` and turns TCP on gets
`url` and `cafile` instead. A private socket serves the daemon user
alone, and every other user would face a refusal at connect. The
`url` is the listener's own address, the one name the daemon's
certificate covers. A wildcard `listenAddress` connects on the host
itself. A remote client needs `listenAddress` set to the name it
connects to. The keys set here win over those defaults, and the rest
are the keys of the [client config
file](cli.md#the-client-config-file). On a host whose file points at
the TCP listener, the token's file is the key left to add:

```nix
programs.msks.settings = {
  token_file = "/etc/msks/token";
};
```

A host that runs the client alone sets the address, the CA file, and
the token's file itself. [The TCP listener for remote
clients](#the-tcp-listener-for-remote-clients) shows that
configuration.

The token file must be readable by every `msks` user. The socket
listener needs no token file: members of the `msks` group connect with
no config.

The [NixOS module](nixos.md) chapter goes through the settings areas one
at a time: the LLM proxy, egress and the host firewall, seed images and
storage, secrets, and upgrades.

The file holds paths and addresses, never a secret: `token_file` and
`identity_file` point at the files that hold them. Write those paths as
plain strings, as in the example. The module refuses a Nix path in this
layer, as a path value (`./token`) or inside a string interpolation
(`"${./token}"`). Both spellings copy the file into the world-readable
store. The client refuses an unknown key at load, and the error gives
the key and the valid ones.

A user with a config of their own keeps `~/.config/msks/msks.yaml`:
the client reads it over the system file. A daemon host that wants no
client layer at all sets `programs.msks.enable = false`.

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

The NixOS host performs the same install through
`security.wrappers`. `--uninstall` removes the file, and the
directory leaves with it when nothing else holds it. The
[mounts chapter](mounts.md) documents the helper's contract.

The run ends with a summary: the venv, the wrapper and its caps, the
owner-exec helper, the account line, the sysctl, the modules file,
the tools' paths, `/dev/kvm`, the login PATH block, the client links,
the consent verdict, the detected uplink, and the service line.

## Setup on a Debian host

The platform gate accepts the `debian`, `ubuntu`, and `linuxmint`
os-release IDs with those release floors. Older Ubuntu and Mint
archives lack `virtiofsd`, which the setup requires.

One version caveat: host mounts need virtiofsd 1.13.0 or newer, and
Linux Mint 22's archive ships 1.10.0. `msksd doctor` gives the gap,
and the workaround is a self-built virtiofsd pointed at with
`MSKSD_VIRTIOFSD` (see [mounts](mounts.md)).

## Setup on a Fedora host

The Fedora tool runs the same phases over its own package map and
verbs. The run installs through dnf the packages a stock Fedora
answers without: `conntrack-tools`, `qemu-img`, `tmux`, `virtiofsd`,
and the consent stack's `libnetfilter_queue` when the linker cache
lacks the soname. A stock install already carries the rest of the
probed set (`setpriv`, `setcap`, `ip`, `nft`, `modprobe`, `sysctl`,
the e2fsprogs trio, `mkisofs`, `ssh`, and `rsync`), so those probes
read present and the run moves on. The CA probe runs Fedora's own
command, `update-ca-trust` (the ca-certificates package), where the
Debian map probes `update-ca-certificates`.

The group commands run through `usermod -aG` and `gpasswd -d`, and
the uninstall summary's removal line is dnf's.

The same pieces land at the same paths for the same reasons the
inventory above documents. `--uninstall` reverses the run the same
way.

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

Install `uv` (from Brew or [astral.sh](https://docs.astral.sh/uv/)),
then run the tool through it. The tool provisions its own Python 3.14:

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
run's last line names that file. An existing file stays as it is.
When the kept file does not reach this daemon, the run prints
the `MSKSC_URL`, `MSKSC_TOKEN`, and `MSKSC_CAFILE` exports beside
the alias entry to paste into the file. Each export overrides its
key in the file for every command but `msks --daemon`. Paste the
exports only into a shell that needs them. When the shell already
carries `MSKSC_URL`, `MSKSC_TOKEN`, `MSKSC_CAFILE`, or
`MSKSC_SOCKET`, the last line lists the variables, because each
one overrides the file in that shell.

The dictation prerequisites land with the run (#1216). The GUI's
dictate pill calls `pw-record`, `pw-cat`, and `notify-send`. A stock
Mac carries none of the three. The tool brews the two engines the Mac
can hold: `whisper.cpp` provides `whisper-cli`, and `ffmpeg` captures.
It then lands three shims at the brew prefix's bin, beside the client
links. `pw-record` captures through ffmpeg's avfoundation,
`pw-cat` plays through `afplay`, and `notify-send` shows the
notification through `osascript`. Each shim carries the tool's
sentinel. A foreign file at a shim path refuses by name, and the
uninstall arm removes only the tool's own shims. The brew packages
stay on uninstall, the Linux tools' rule for shared packages.

The first recording asks macOS for the microphone. The prompt shows
the name of the terminal that launched the GUI, and the grant lands
in Privacy & Security. The capture device is the desktop's default
input. The Device setting in the GUI selects another one by its
avfoundation index, and `ffmpeg -f avfoundation -list_devices true -i
""` lists the indexes. `PW_RECORD_AUDIO_INDEX` overrides the setting
for one launch.

The msksd VM that `msks-setup-macos-host` creates from the shipped
Lima template is the host that shares Mac folders into workspaces.
The VM mounts them under its reserved prefix and forwards each
attached share to the workspace that asked for it; see the [mounts
chapter's macOS section](mounts.md#shares-on-a-macos-host).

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
