# The NixOS module

This chapter shows the NixOS install and then configures the daemon
and the host's client, area by area, in Nix. Every example sits in the
same two settings layers: `services.msksd.settings` writes the
daemon's `msksd.yaml`, and `programs.msks.settings` writes the host's
client config. [Every daemon key, and the host's client
config](#every-daemon-key-and-the-hosts-client-config) states the
rules both layers follow.

## Installing the module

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
unix socket at `/run/msks/msksd.sock`, shared with the `msks` group. A
local user is the one who sets nothing, so the socket is the module's
default. An account joins that group through
`services.msksd.operators` (the default is empty; see [Connecting the
client](#connecting-the-client)). The shell that ran the switch keeps
the groups it started with, and the connect note names what its
session needs before the first `msks`. A client on another host needs
the TCP listener, which comes
with `services.msksd.tcp.enable = true` (see [The listener](#the-listener)).

Egress is on by default, and the unit finds its uplink itself. At each
start it reads the host's default-route interface (`ip route show
default`) and hands it to the daemon as `MSKSD_EGRESS_UPLINK`. A
default route that moves between boots needs no change in the config.
Set `services.msksd.egress.uplink` to a name when the default route is
not the interface to NAT behind. A start that finds no default route
fails, and the journal says to set the option; the unit retries until a
route appears. A route that moves while the daemon runs needs a
restart.

A bare enable leaves the image catalog empty, and `msks create`
refuses until the catalog holds an image. [Seed images and
storage](#seed-images-and-storage) walks a fresh host from
`services.msksd.enable = true` to `msks create`. Three paved paths
fill the catalog: one line through the flake's own guest archive,
an import from the published channel, and the TUI's import picker.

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
  the accounts that join it (see [The listener](#the-listener)).
- **The settings files, and the client.** The module generates
  `msksd.yaml` into the nix store at build time, with every tool path
  pointing into the store. The one exception is `virtiofsd_as`, the
  host-share helper, which points at the setuid wrapper the module
  installs under `/run/wrappers/bin` (see [Host
  shares](#host-shares)). It also turns `programs.msks` on: the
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

### The package the module runs

The default `services.msksd.package` is the flake's own pinned
build: `msks.packages.<system>.msksd`, built against the nixpkgs
revision the msks flake pins. The daemon's dependencies come from
that pin, so the host's own nixpkgs carries none of them. The
unit, the PATH binaries, and the daemon closure are one
derivation. The tools the generated settings file pins (qemu-img,
virtiofsd, cloud-hypervisor, the rest) still come from the host's
own nixpkgs.
An aarch64 host gets `msks.packages.aarch64-linux.msksd` by the
same default.

The GUI is in the closure. The package builds the Qt binding,
its shiboken6 runtime, and the terminal's VT library from the
exact PyPI wheels the project's lock pins
(`nix/pyside6-essentials-pkg.nix`, `nix/shiboken6-pkg.nix`,
`nix/pyghostty-pkg.nix`), patched against the pinned set's
system libraries. A bare `msks` on a module host opens the
window, and the embedded terminal loads its library from the
wheel. The wheels install about 260 MB. The system libraries
they link add about 85 MB more, for about 346 MB of closure
growth over the build without them.
A host that composes its own package owns the GUI's standing
the same way it owns the daemon's dependencies.

A host that overrides `services.msksd.package` owns the
composition it points at. The module verifies nothing about it,
and this chapter documents no recipe for building one. The
wheel's dependency floors in `pyproject.toml` are the contract
an override must satisfy. A miss fails the wheel's runtime-deps
check at build time.

Under the daemon, `programs.msks.package` defaults to
`services.msksd.package`, so the PATH binaries come from the same
derivation. Pinning `programs.msks.package` alone changes only
the PATH binaries. A host that runs the client alone pins
`programs.msks.package` the same way.

## The listener

The module's API has two listeners: the unix socket for a client on
the host, and the TCP listener for a client on another host.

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
makes the same grant for an account the config declares.

A session picks the membership up at its next login. A shell that was
already open, such as a terminal tab from before the switch, keeps the
groups it started with. Its `msks` answers:

```text
msks: cannot reach http://unix: [Errno 13] Permission denied
```

The refusal is the socket directory, not the daemon: the unit owns
`/run/msks` at 0750 `msksd:msks`, and a session without the group
cannot walk into it. Three things make the session current.
`newgrp msks` starts a subshell that carries the group, and is the
per-shell fix. A log out and back in gives the account's next login
the group. On a desktop, the whole display session needs that
restart, because every window it opens shares its group set. A reboot
has the same effect. The account that ran the `nixos-rebuild switch`
needs one of the three before its first `msks`.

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

`listenAddress`, `port`, and `openFirewall` apply to the TCP listener.
The port defaults to `8660`. A port below 1024 keeps
`CAP_NET_BIND_SERVICE` on the unit even with egress off.

A remote client exports three variables:

```bash
export MSKSC_URL=https://hv-1.example.com:8660
export MSKSC_TOKEN=<a bearer token minted from the bootstrap token>
export MSKSC_CAFILE=hv-1-ca.pem
```

The `environmentFile` (see [Secrets](#secrets)) carries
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

## Every daemon key, and the host's client config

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

The sections below go through the settings areas one at a time: the
LLM proxy, egress and the host firewall, host shares, seed images and
storage, secrets, and upgrades.

## The LLM proxy

The [LLM proxy](llm.md) gives each workspace the daemon's model list. The
daemon holds the provider keys and makes the upstream connection, so no key
enters a workspace. Each workspace's proxy listener binds `llm_port` (the
default `8770`) on that workspace's tap, and only the workspace reaches it.
With an empty list (the default) nothing binds, and no proxy port opens on
any tap.

The model list is `llm_models`, a list of mappings in the file's own
spelling. A `params` mapping is LiteLLM's `litellm_params`. This host serves
claude-code's Messages route in passthrough mode and an OpenAI model beside
it:

```nix
services.msksd.settings.llm_models = [
  {
    model_name = "claude-sonnet-4-5";
    params = {
      model = "anthropic/claude-sonnet-4-5";
      api_key = "file:/etc/msks/anthropic.key";
    };
  }
  {
    model_name = "gpt-4o";
    params = {
      model = "openai/gpt-4o";
      api_base = "https://api.openai.com/v1";
      api_key = "file:/etc/msks/openai.key";
      rpm = 10;
    };
  }
];
```

**Provider keys stay out of the store.** The generated `msksd.yaml` is
world-readable, so a key written as a literal in `services.msksd.settings` would be
world-readable too. Spell the key as a `file:` reference, as above, and keep
the file on the host readable by the daemon's account alone: owner `root`,
group `msksd`, mode `0640`. A default key for entries that give none is
`llm_api_key`, and it takes the same `file:` form:

```nix
services.msksd.settings.llm_api_key = "file:/etc/msks/openai.key";
```

The environment is the other path. `MSKSD_LLM_API_KEY` in
`services.msksd.environmentFile` (see [Secrets](#secrets)) holds a key that
no file in the store carries at all.

**Applying a change.** The unit runs the daemon against the generated file's
store path, so a changed list is a new file and a new unit, and
`nixos-rebuild switch` restarts the daemon. The stop's signal goes
to the daemon alone: the unit's `KillMode` is `mixed`, and the
workspace VMs the daemon spawned are not signalled while the daemon
shuts down. The daemon stops its running workspaces on the way down
by pressing each guest's power button, and the guest's own shutdown
writes its unsaved data to its disks. The workspaces stay stopped
after the switch. Plan the
switch for a quiet moment, and start the workspaces again afterwards. A
guest that refuses to power off is killed once the daemon exits,
inside the unit's stop timeout. The
[LLM proxy](llm.md#sighup) chapter's `SIGHUP` reload reads a changed file
into a running daemon, but the unit's file is a store path, so on NixOS the
new list arrives through the restart.

## Egress

`services.msksd.egress.enable` turns the whole egress stack on (the
default) or off, and `services.msksd.egress.uplink` names the interface the
masquerade uses. [Installing the module](#installing-the-module) describes
the uplink default and the start-time retry.

The other egress keys pass through `services.msksd.settings`.
`egress_mode` is the consent mode new workspaces get (`allow`, `static`, or
`interactive`; see [Egress Consent](egress-consent.md)). `egress_dns_upstream`
is the resolver the daemon's forwarder relays to. `egress_subnet` is the
pool each workspace's `/30` is carved from. The
[Guest Networking](networking.md) chapter explains what each does.

```nix
services.msksd.settings = {
  egress_mode = "interactive";
  egress_dns_upstream = "1.1.1.1";
};
```

**The host firewall.** The daemon manages its own nftables tables for the
taps. NixOS's `networking.firewall` is on by default and drops input
traffic on every interface it does not trust, and a guest's DHCP, DNS, and
proxy requests arrive on its tap. With egress on, the module passes the
taps through the firewall itself: the `iptables` backend trusts the
interface prefix `msks-+`, and the `nftables` backend gets
`iifname "msks-*" accept` in its input chain and, when the host filters
forwarding (`filterForward`), in its forward chain. The taps are named
`msks-` followed by ten hex characters. With egress off the module adds
nothing. The daemon's per-workspace chains still apply after the
firewall's accept: the ingress chain admits only the services a workspace
is meant to reach (DHCP, the resolver, and the interceptor, proxy, and LLM
ports when they are armed), and the egress chain enforces the workspace's
consent mode.

## Host shares

A workspace attaches a host directory through virtiofs, and each
attached share runs one `virtiofsd`. The module writes the two keys a
share's start needs into `msksd.yaml`. `virtiofsd` points at the
binary of `services.msksd.virtiofsd`, the host's `pkgs.virtiofsd` by
default. `virtiofsd_as` points at the
setuid helper the module installs through `security.wrappers` at
`/run/wrappers/bin/msks-virtiofsd-as`. The helper is built from this
repository's source, with the same package's binary compiled in as the
one it execs. The daemon compares the two paths at every
cross-owner start and refuses a pair that differs. The module's pair
always agrees, on every pin.

A host whose virtiofsd sits below the mounts' 1.13.0 floor, or one
that wants a newer virtiofsd than its nixpkgs, pins the package:

```nix
# the host's own package, built from a newer virtiofsd
services.msksd.virtiofsd = pkgs.callPackage ./virtiofsd.nix { };
```

Both keys move in the same switch: the generated file carries the
pin's binary path, and the helper is rebuilt with the pin compiled
in. The `MSKSD_VIRTIOFSD` environment variable serves the Debian and
Fedora hosts, whose setup tools install the distro's package. On a
module host it reaches only the shares the daemon runs as itself,
because the helper's compiled target stays behind. Every
cross-owner share then refuses at start. The option is the module
host's route.

Both values are paths, and the daemon uses a path exactly as written.
The unit's PATH carries neither the store's `bin` directory nor the
wrapper directory. A bare name in either key fails the share's start.

The unit's capability bounding set carries three capabilities beyond
the daemon's own ambient set on a socket host (the module's default):
`CAP_SETGID`, `CAP_SETPCAP`, and
`CAP_SETUID`. The daemon holds none of them. A setuid-root exec
receives the exec'ing process's bounding set, and the helper needs the
three to drop to the share's owner before it execs `virtiofsd`. The
helper drops them again before `virtiofsd` runs. A host without the
socket keeps the bounding set at the ambient set, because a share
owned by another account exists only over the socket.

The account that runs a share's `virtiofsd` is the workspace's owner
(see [Who a share's virtiofsd runs
as](mounts.md#who-a-shares-virtiofsd-runs-as)). A workspace created over
the TCP listener belongs to the daemon's own account, and `virtiofsd`
runs directly as `msksd`. A workspace created over the socket belongs
to the account that created it, and the daemon execs its `virtiofsd`
through the helper as that account. The socket is shared with the
`msks` group by default, and `services.msksd.operators` lists the
host's users who take that path.
`ps` shows that `virtiofsd` under the owner's name.

The daemon account must be able to traverse a share's host path. The
daemon checks the path itself before the share starts. A home created
`0700` (NixOS's default `homeMode`) makes `msks create` refuse and
report the path as missing. A home used as a share root needs mode
`0711` (`users.users.<name>.homeMode`).

`msksd doctor` reports the first key when it reads the same file.
Pass `--config` with the store path in the unit's `ExecStart`
(`systemctl cat msksd` shows it). The `virtiofsd` row prints the
version and the path the file carries, for example
`virtiofsd 1.14.0 ok (/nix/store/<hash>-virtiofsd-1.14.0/bin/virtiofsd)`.
Without `--config`, doctor reads `/etc/msks/msksd.yaml`, which the
module does not write, and the row warns about the bare `virtiofsd`
name instead. The helper has no row. A cross-owner start checks the
helper instead, and a refusal prints the path it could not use.

## Seed images and storage

A fresh daemon starts with an empty image catalog, and `msks create`
refuses until the catalog holds an image. A fresh host fills the
catalog one of three ways. Seed the flake's own guest archive
through the module, import one from the published image channel,
or pick one in the TUI. None of them builds a tar by hand.

**Seed the flake's own archive.** `services.msksd.seedImages` takes
image-archive packages. The module writes each package's store path
into the generated `msksd.yaml`, and the daemon imports the archive
into its catalog at every start, warm when unchanged:

```nix
services.msksd.seedImages = [ msks.packages.x86_64-linux.guest-image-debian ];
```

The archive is part of the host's system closure. A bump of the flake
input carries the new build, and the next start imports it. An
archive that leaves the closure on upgrade stays in the catalog.
`msks image rm` removes it.

A seeded image never takes the default designation by itself. A
catalog with exactly one image answers a bare `msks create` with
that image. One seeded archive is a whole first-workspace setup.
Seed several, and set the image a bare create boots:

```nix
services.msksd.defaultImage = msks.packages.x86_64-linux.guest-image-debian;
```

The settings layer holds the same keys for archives the store does
not carry. Spell the tar's path as a plain string. The option's
store paths join the layer's own list, which stays a list: a
scalar `seed_images` beside the option fails evaluation, with both
spellings in the error. The module refuses a
`settings.default_image` beside `defaultImage`: one designation,
one owner.

```nix
services.msksd.settings.seed_images = [ "/var/lib/msksd/seeds/debian-trixie.tar" ];
```

**Import from the published channel.** Every release publishes the
built guest images to a channel on this repository's GitHub
releases. `msks image import` takes a row's URL directly, and the
daemon downloads it. The first image imported into an empty catalog
becomes the default:

```console
$ msks image import \
  https://github.com/mcdonc/msks/releases/download/images/<hash>/debian.tar.zst
```

Pick the row whose `arch` field matches the host's `uname -m`. The
[Workspace Images](images.md#the-published-image-channel) chapter
documents the channel and its `images.json` manifest.

**Pick the row in the TUI.** The TUI's images page lists the
published channel's rows for the host's architecture. Press `i` on
the workspace list, Enter on a row, and the daemon imports it. A
fresh host needs no image configuration at all. Run `msks`, import
a row, and `msks create` has its image. The [TUI](tui.md#the-images-page)
chapter documents the page, and `image_manifest_url` (the [client
environment](cli.md#client-environment) table) points a fork's or
self-hoster's channel at its own manifest.

The [Workspace Images](images.md) chapter covers the catalog itself:
what an image holds, how imports behave, and how to build your own.

The storage keys set the pressure thresholds `msks storage` reports
(`storage_warn_pct`, `storage_floor_mib`) and the default disk sizes of a
new workspace (`root_mib`, `home_mib`). The [Storage](storage.md) chapter
explains the budget.

```nix
services.msksd.settings = {
  storage_warn_pct = 85;
  home_mib = 40960;
};
```

## Secrets

The generated `msksd.yaml` is world-readable in the store, so a secret goes
in `services.msksd.environmentFile` as an `MSKSD_*` variable. The unit reads
the file at each start, and it keeps restarting until the file exists. The
environment overrides the file's key, so a variable in the file wins over
the same key in `services.msksd.settings`. The [Configuration](config.md) chapter's
table names each key's variable.

Three variables that hosts set most often:

```text
MSKSD_BOOTSTRAP_TOKEN=...     the daemon's first API credential
MSKSD_LLM_API_KEY=...         the default provider key for the LLM proxy
MSKSD_AUDIT_HMAC_KEY=...      signs the egress consent rows
```

A host on the socket alone with the default settings sets none of
them. A store path would copy the secret into the world-readable
store. Point the option at a plain path on the host:

```nix
services.msksd.environmentFile = "/etc/msks/env";
```

## Upgrading

The flake input pins the revision. Bump it in the host's `flake.lock`
(`nix flake update msks`), run `nixos-rebuild switch`, and the switch
restarts the daemon on the new version. Workspaces stop on the way down and
stay stopped, as for any restart. The `msks` on the host's PATH is the same
derivation as the daemon, so the client upgrades in the same switch.

## The module's own checks

The flake carries three checks. `checks.module` evaluates the module
under a minimal NixOS configuration and asserts the unit, the
generated files, and the groups per branch. It pins the default:
`services.msksd.enable = true` alone evaluates to a daemon file with
the socket path and `socket_group: msks`, an empty `host`, and a unit
with `/run/msks` and the `msks` group beside `kvm`. On every branch it
reads `virtiofsd` and `virtiofsd_as` from the generated `msksd.yaml` and
compares both with the module's own values. One branch sets
`services.msksd.virtiofsd` to a stand-in package. The helper derivation
the module builds against the pin carries the stand-in's binary in
its `passthru`, and the generated file's `virtiofsd` takes it. The
check reads both keys from the file, so a pin that misses either
side fails.
One branch seeds through `services.msksd.seedImages` beside the
settings layer's own `seed_images`. The check reads the composed
list and the option's `default_image` from the generated file. It
also pins both refusals: a `settings.default_image` beside the
option, and a non-list `seed_images` beside it. Every key the
module generates for `msksd.yaml` has a frame matching the
message its refusal spells. The remedy names the first-class
option to use, or the tool path the module pins. One more frame
holds the count at eighteen, so a key that stops being refused
fails. The five module-level refusals each have
their own frame: a `stateDir` away from `/var/lib/msksd`, a
config with neither listener on, `openFirewall` without
`tcp.enable`, a `socket.group` of `msksd`, and the socket without
`security.enableWrappers`.
`checks.host` boots four NixOS VMs. The first starts the module's
unit with the Debian guest archive seeded through
`services.msksd.seedImages`, asserts the seeded catalog at the
unit's first start, keeps a manual `msks image import` as its own
subtest for the client path, and boots a workspace with a host share
over the shared socket. The unit must be active, the
socket shared with the `msks` group, a member connecting with no
token, a non-member refused, the share's `virtiofsd` running as the
workspace's owner,
and the share readable from the guest. A restart of the unit while
the workspace runs stops the workspace. Every `nixos-rebuild switch`
takes this path. `msks start` afterwards brings the workspace back
to running, and its share reads again through the forward. A second
VM runs the module with `egress.enable = false`: the socket on, no
egress machinery. The unit holds no ambient egress
capability, the host loads no egress kernel module and arms no tap
rule, and a workspace created with `--no-egress` boots without a
NIC. Two more VMs run the bare enable with no `egress.uplink`, the
branch the resolver serves. One boots with a default route: the
unit reaches active, and the host's nftables ruleset carries the
masquerade rule behind the device the resolver read off the route.
The other boots with no default route: the unit fails with the
resolver's journal sentence, keeps restarting, and comes up when
the route arrives. `checks.host-tcp` boots two
VMs: the module's daemon on one, serving the TCP listener alone,
and a client host on the other, running `programs.msks` with no
daemon. The unit waits for its secrets file before it starts, the
client connects with the token from that file, a wrong token is
refused, and a client that does not trust the daemon's CA is
refused at the TLS handshake. Run them on a pinned checkout
before a switch:

```console
nix build github:mcdonc/msks#checks.x86_64-linux.module
nix build github:mcdonc/msks#checks.x86_64-linux.host
nix build github:mcdonc/msks#checks.x86_64-linux.host-tcp
```

The three checks exist for `aarch64-linux` too. CI runs the module's
evaluation check there, on an arm64 runner. The VM lanes stay on
x86_64. The hosted arm64 runners expose no `/dev/kvm` (#1287), and
the `host` check's workspace microvm needs nested KVM.

The host check needs `/dev/kvm` on the machine that builds it: the
workspace's microvm runs first-level inside the test VM, over nested
KVM. The check is verified on Intel hosts. It is not verified on
AMD. On the hosted AMD runners the CI pool draws, whose `/dev/kvm`
nests through a cloud hypervisor, the microvm ran at a small
fraction of its Intel speed and the check did not finish (#1266).
The TCP check boots no workspace. It needs no nested KVM, and it
runs on every CI runner class. CI runs both VM checks in
the `NixOS host module` workflow on every change
that touches the module, the wheel's sources, the guest archive, or
the tests.
