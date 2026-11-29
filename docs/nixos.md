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

Three variables are the ones most hosts set:

```text
MSKSD_BOOTSTRAP_TOKEN=...     the daemon's first API credential
MSKSD_LLM_API_KEY=...         the default provider key for the LLM proxy
MSKSD_AUDIT_HMAC_KEY=...      signs the egress consent rows
```

Point the option at a plain path on the host, never at a store path:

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

The flake carries `checks.module`, a build that evaluates the module under a
minimal NixOS configuration and asserts the unit, the generated files, and
the groups per branch. Run it on a pinned checkout before a switch:

```console
nix build github:mcdonc/msks#checks.x86_64-linux.module
```
