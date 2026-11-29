# The NixOS module

The [NixOS hosts](installation.md#nixos-hosts) section of the installation
chapter shows the install: the flake input, the module import,
`services.msksd.enable = true`, and the rules of the two settings layers.
This chapter configures the daemon and the host's client area by area, in
Nix.

Every example sits in the same two layers. `services.msksd.settings`
holds the `msksd.yaml` keys the module does not generate, and
`programs.msks.settings` holds the host's client config. A key is spelled
the way its file spells it, and lists and mappings pass. The
[Configuration](config.md) chapter lists every daemon key with its default
and its environment variable.

## The listener

The module's default listener is a unix socket at
`/run/msks/msksd.sock`, shared with the `msks` access group. It is
the listener `msks-setup-debian` and `msks-setup-fedora` give their
local users. Peer credentials identify each local user, so a group
member runs `msks` with no token and no CA file, and the daemon
attributes a member's workspaces to that member. A local user is the
one who sets nothing, so the socket is the default.
`services.msksd.operators` lists the accounts that join the group:

```nix
services.msksd.operators = [ "alice" ];
```

The TCP listener (HTTPS + WSS with TLS and bearer tokens) serves a
client on another host. `services.msksd.tcp.enable = true` serves it
beside the socket, and `listenAddress`, `port`, and `openFirewall`
apply to it. `services.msksd.socket.group = null` keeps the socket
private to the daemon's account. With TCP on, the host's client
config then points at the TCP listener with `url` and `cafile`,
completed by a `token_file`. The installation chapter's [Connecting
the client](installation.md#connecting-the-client) and [The TCP listener
for remote clients](installation.md#the-tcp-listener-for-remote-clients)
sections show both shapes.

`checks.module` (see [below](#the-modules-own-checks)) pins the
default: `services.msksd.enable = true` alone evaluates to a daemon
file with the socket path and `socket_group: msks`, an empty `host`,
and a unit with `/run/msks` and the `msks` group beside `kvm`.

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
`nixos-rebuild switch` restarts the daemon. The daemon stops its running
workspaces on the way down, and they stay stopped after the switch. Plan the
switch for a quiet moment, and start the workspaces again afterwards. The
[LLM proxy](llm.md#sighup) chapter's `SIGHUP` reload reads a changed file
into a running daemon, but the unit's file is a store path, so on NixOS the
new list arrives through the restart.

## Egress

`services.msksd.egress.enable` turns the whole egress stack on (the
default) or off, and `services.msksd.egress.uplink` names the interface the
masquerade uses. Its default resolves the host's default-route interface at
each start. The [NixOS hosts](installation.md#nixos-hosts) section describes
both.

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
setuid helper the module installs at
`/run/wrappers/bin/msks-virtiofsd-as`. The helper is built from this
repository's source, with the same package's binary compiled in as
the one it execs. The daemon compares the two paths at every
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

`seed_images` is the list of container-image tars the daemon imports into
its catalog at every start, and `default_image` is the tar it imports and
designates as the default on first boot. Both pass through
`services.msksd.settings` as plain strings. The [Workspace Images](images.md)
chapter covers the catalog.

```nix
services.msksd.settings = {
  seed_images = [ "/var/lib/msksd/seeds/debian-trixie.tar" ];
  default_image = "/var/lib/msksd/seeds/nixos.tar";
};
```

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
them. Point the option at a plain path on the host, never at a store
path:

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

The flake carries two checks. `checks.module` evaluates the module
under a minimal NixOS configuration and asserts the unit, the
generated files, and the groups per branch. On every branch it reads
`virtiofsd` and `virtiofsd_as` from the generated `msksd.yaml` and
compares both with the module's own values. One branch sets
`services.msksd.virtiofsd` to a stand-in package. The check reads the
stand-in's binary from the generated file and from the helper's
`--print-target` answer, so a pin that misses either side fails.
`checks.host` boots a NixOS VM, starts the module's unit, imports the
Debian guest archive, and boots a workspace with a host share over
the shared socket. The unit must be active, the socket shared with
the `msks` group, a member connecting with no token, a non-member
refused, the share's `virtiofsd` running as the workspace's owner,
and the share readable from the guest. Run them on a pinned checkout
before a switch:

```console
nix build github:mcdonc/msks#checks.x86_64-linux.module
nix build github:mcdonc/msks#checks.x86_64-linux.host
```

The host check needs `/dev/kvm` on the machine that builds it: the
workspace's microvm runs first-level inside the test VM, over nested
KVM. The check is verified on Intel hosts. It is not verified on
AMD: nested SVM speed depends on the hypervisor chain above the
host, and on an AMD host whose `/dev/kvm` nests through another
hypervisor (a cloud VM) the microvm runs at a small fraction of its
Intel speed. The check does not finish there (#1266). CI runs it
in the `NixOS host module` workflow on every change
that touches the module, the wheel's sources, the guest archive, or
the test.
