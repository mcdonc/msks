# Development environment

Msks uses [devenv](https://devenv.sh) as development environment. A checkout
of this repository presets, seeds, and runs for development via `devenv shell`
or `devenv processes up`. The published chapters describe the deployed product;
this one describes the developer's tree: the shell, the dev daemon, the client
presets, and the dev identity.

Apologies for the quality of these docs, they have not been edited carefully
and probably won't make much sense except in snippets. Until they are edited
into some sense, if you would like to participate in development, and need
help, ask via a GitHub issue.

## The dev daemon

A development host (this repository's checkout) runs the daemon
through devenv. `msks-dev` seeds a per-worktree state dir with
its own port, token, and socket, and execs `msksd` through
`/run/wrappers/bin/msks-caps`, the wrapper the host's NixOS
configuration installs; on a host NixOS does not manage the
script finds the setup tool's `/usr/local/bin/msks-caps` by
itself (`DEV_CAPS` gives another path outright). The tool is
`msks-setup-debian-host` on a Debian host and
`msks-setup-fedora-host` on a Fedora host. There the wrapper is
the dev daemon's path alone: it lands root:`msks` mode 0750, and
the account running `msks-dev` must hold the `msks` group — the
setup tool grants it to `$SUDO_USER`, and the membership applies
at the next login. A session that predates the grant meets
`Permission denied` on the wrapper; log out and back in.

The same daemon is the default `devenv processes up` process:
the manager runs `scripts/dev-daemon.sh` in the foreground, and
Ctrl-C stops it through the daemon's own graceful path.

## Developing on a macOS host

The devenv shell carries the same edit→lint→test loop on a Mac
that it carries on Linux: `msks-preflight` runs every commit gate
(with the suite under the off-Linux coverage floor), the client
talks to any daemon the Mac can reach, and the docs build renders.
The daemon itself is a Linux program (it drives cloud-hypervisor
on `/dev/kvm`), so the dev daemon, the `msksd` process, and the
smoke tests run on a Linux host, and the `msksd` process is
registered on Linux hosts only. On a Mac, `devenv processes up`
exits at once (`No 'processes' option defined`, then
`No processes defined`), and `msks-dev` refuses with a pointer
back to this chapter; both refusals are the platform split
working as designed, a broken devenv.nix they are not.

The product install on a Mac is [the macOS app](macos-app.md).
The shell tool `msks-setup-macos-host` serves the development
path. The tool installs the PyPI release by default, and
`--wheel` installs a build from this tree into the Lima VM.

Two paths take a Mac to a live daemon.

### The Linux dev host, from the Mac

The daemon runs under this chapter's dev-daemon workflow on a
Linux host (a dedicated dev machine or the same checkout
elsewhere), and the Mac's client talks to it through an ssh
tunnel: the daemon binds 127.0.0.1 and mints its certificate for
that name, so the tunnel keeps verified TLS end to end.

Copy the remote worktree's dev-daemon state trio (`port`,
`bootstrap-token`, `msks-ca.pem`) into the Mac worktree's own
state dir:

```bash
mkdir -p .devenv/state/msksd
scp <linux-host>:<remote-tree>/.devenv/state/msksd/{port,bootstrap-token,msks-ca.pem} \
    .devenv/state/msksd/
```

The trio is exactly what [The client presets](#the-client-presets)
reads: with the three files in place, every fresh devenv shell on
the Mac exports `MSKSC_URL`, `MSKSC_TOKEN`, and `MSKSC_CAFILE` by
itself, pointing at 127.0.0.1 and the port the `port` file gives.
The tunnel's local side matches that port, so the preset URL
arrives on the forward:

```bash
ssh -fN -L 8660:127.0.0.1:8660 <linux-host>   # 8660 = the port file's
                                               # port, both sides
```

A different local port works when 127.0.0.1:8660 is already
spoken for (the Lima path below claims it too): forward that
port instead and re-point `MSKSC_URL` inside the shell. The
state trio's preset wins over a value exported before entry (the
`port` file gates it), so unset or override the variable after
the shell opens.

`msks console` reaches a running workspace from the Mac over the
same trio. `msks ssh` and `msks rsync` additionally authenticate
with the dev identity that created the workspace, the Linux
tree's `.devenv/state/msksc/identity`. Copy that file over the
Mac's own minted one, or point `MSKSC_IDENTITY_FILE` at the same
personal key on both hosts (see [The dev
identity](#the-dev-identity)).

### The Lima host, from a build in hand

`msks-setup-macos-host` (the [installation chapter's Apple Silicon
section](installation.md#macos-on-apple-silicon-hosts)) runs msksd inside
its own Lima VM on the Mac and writes the client config: an
end-to-end daemon with no separate Linux host. The tool installs
the PyPI release matching its own version; `--wheel` installs a
build from this tree instead:

```bash
devenv --quiet shell -- uv build                 # dist/msks-<version>-py3-none-any.whl
devenv --quiet shell -- msks-setup-macos-host --wheel dist/msks-<version>-py3-none-any.whl
```

The VM runs the built wheel, not the working tree: each iteration
rebuilds the wheel and re-runs the tool (every phase is idempotent,
and the daemon restarts through its systemd unit). Use this path to
verify a change end to end on the Mac itself; the Linux dev host
above stays the faster inner loop.

### Building the macOS app

`scripts/build-app.sh` builds the bundle the release publishes:
`dist/msks.app` and `dist/msks.app.zip` from the tree in hand.
Run it from the repo root inside the devenv shell. The first run
fetches the pinned pieces (the interpreter, the Lima release,
the dictation engine sources) and caches them under `vendor/`.
`--release-name` gives the zip the release asset's name,
`msks-<version>-macos-arm64.app.zip`. The macOS workflow's
`build-app` job builds the bundle and runs the post-extract smoke
(`scripts/smoke-app.sh`) whenever the Mac client surface changes.
A broken bundle fails the lane before it fails a user.

The smoke checks the unzipped bundle the way a user's download
lands: the strict codesign verify, the Gatekeeper rejection,
every launcher exec, and the app's own `--version` word. The
GUI pass (`scripts/smoke-app-gui.py`) builds the main window
offscreen over a stopped bridge and paints it to a PNG, then
builds one terminal and proves it parsed its child's words.
Run it by hand on a built zip:

```bash
devenv --quiet shell -- ditto -x -k dist/msks-*-macos-arm64.app.zip /tmp/app-smoke
devenv --quiet shell -- scripts/smoke-app.sh /tmp/app-smoke/msks.app --report /tmp/smoke-report
```

The `--report` dir holds the smoke's inspection artifacts: the
Gatekeeper transcript and the GUI pass's PNGs. The release
workflow attaches the same report to its run. A nightly
scheduled run of the same workflow builds and smokes the bundle
from `main` between releases. A Qt bump or a wheel change that
breaks the bundle surfaces in the nightly run, before a tag. The
[macOS app chapter](macos-app.md) documents the user-facing
install.

## The daemon's config file

The dev daemon runs bare: `scripts/dev-daemon.sh` points
`MSKSD_CONFIG_DIR` at the devenv root. The daemon's durable
settings therefore live in `<repo>/msksd.yaml`, seeded as
the commented template by the script on first daemon start and
untracked, so local edits stay personal. The daemon itself writes
no config file (#1227). The environment the dev script
exports (API port, state dir, egress wiring) wins over file
values under the precedence the [Configuration](config.md)
chapter documents.

## The client presets

The devenv shell presets the client's connection to the
worktree's own dev daemon. Once the dev daemon has served once,
a fresh devenv shell needs no exports: the token and CA come
from the dev-daemon state dir, `.devenv/state/msksd/`:

```bash
msks ls        # presets: https://127.0.0.1:8660, the worktree's
               # token, and .devenv/state/msksd/msks-ca.pem
               # (verified TLS)
```

The same shell presets `MSKSC_CACHE_DIR` at the worktree's own
`.devenv/state/msksc/cache/`, so each checkout's client state
stays its own and one tree's cache entry is never read by
another. A non-empty value exported before entering the shell
survives the preset; an empty one counts as unset.

Targeting a hand-run bare-host daemon instead (no managed
process; `msks-dev-ready` then `msksd` from a shell) takes the
explicit pair from its state, with its own CA:

```bash
export MSKSC_URL=https://127.0.0.1:8660
export MSKSC_TOKEN=$(cat .devenv/state/msksd/bootstrap-token)
export MSKSC_CAFILE=.devenv/state/msksd/msks-ca.pem
```

## The dev identity

A checkout's devenv shell presets `MSKSC_IDENTITY_FILE` at the
worktree's own dev identity (`.devenv/state/msksc/identity`),
minted passphrase-less the first time the shell opens, so the
smokes and `msks-dev` have a key without touching yours. The
preset fills an unset variable: a non-empty
`MSKSC_IDENTITY_FILE` you exported before entering the shell
survives, and so does the file's `identity_file` (the
environment preset lands only when you gave nothing). Pointing the
dev identity at your own key (a symlink over the minted file)
works, with the identity chapter's rules: the passphrase prompt
appears when the daemon's rows are locked under it and no agent
holds it. See [The key files](first-run.md#the-key-files).

## Doctor on the dev host

The dev daemon runs bare: `scripts/dev-daemon.sh` points
`MSKSD_CONFIG_DIR` at the devenv root. A hand-run `msksd doctor`
in the shell therefore resolves the same `<repo>/msksd.yaml`
the daemon serves with. The environment the dev script exports
(API port, state dir, egress wiring) wins over file values
under the precedence the [Configuration](config.md) chapter
documents.

## Development

Install [nix](https://nix.dev/manual/nix/latest/install/) and
[devenv](https://devenv.sh/getting-started/) on any Linux host (a
NixOS host is not required). Enter the environment (Python 3.14, uv
venv, cloud-hypervisor + ch-remote, qemu, the pytest toolchain,
xenon):

```bash
devenv shell
```

All scripted/CI invocations disable dotenv loading:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- <command>
```

Run the test suite the way CI runs it (`-n auto` is never optional;
see AGENTS.md for the coverage story):

```bash
devenv --quiet -O dotenv.enable:bool false shell -- unit-tests
```

The run deselects the tests marked `real_guest` (#1250): the smoke
tests that boot real VMs and the three real-image imports. CI's unit
job carries no built guest assets and never runs them. On a host with
the assets built they are the slowest tests in the suite. The smoke
workflows and `guest-assets.yml` run them by path. To run the core lane
by hand after `msks-build-guest`, use the smoke lanes' path with
`--no-cov`: `pytest src/msks/tests/test_smoke/core --no-cov`.

A gated run ends with the coverage total and the gate verdict. The
per-file table that used to follow is gone (#1340). The table pass
was a second single-threaded parse of every source file, about 3.6
seconds of a 60-second run. To see gaps after a run, use
`scripts/covgaps.py` for the files you list, or
`python -m coverage report` for the full table. When the gate fails
in CI, the run uploads its `.coverage` as an artifact. Unzip it at
a checkout's root and `scripts/covgaps.py` prints the gaps with no
re-run. CI's unit job bounds the suite at eight minutes (#1509),
the same wall-clock budget idea the pre-flight carries. A wedged
run fails the job at the budget, and the step's log tail shows the
last reported test.

Scoped iteration picks only tests whose coverage touches changed lines
(the same deselection applies):

```bash
devenv --quiet -O dotenv.enable:bool false shell -- testmon
```

Complexity gate (also runs as a pre-commit hook):

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-xenon
```

Type-check gate (also runs as a pre-commit hook). Astral's `ty`
checks the whole tree against `scripts/ty-baseline.json`. The
baseline is a ratchet: a diagnostic the tree gains fails the gate,
and an entry whose diagnostic was fixed fails it too, so fixes
prune the baseline in the same commit. Growth is a deliberate
baseline diff with the reason:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-ty
devenv --quiet -O dotenv.enable:bool false shell -- msks-ty --update-baseline
```

The Python-side pre-commit gates' full offender list in one pass:
all ruff and deferred-import findings, every xenon offender, every
ty diagnostic over the baseline, and
the jscpd report, plus (when sources under `src/msks/` changed)
every missing coverage line and branch arc for the changed files
after one gated suite run. The ten lint and complexity sections run
concurrently, so the pass takes the slowest of them before the suite
starts. The suite run itself is bounded by a six-minute wall-clock
budget (#1504): a wedged run fails the gate loudly inside the budget
instead of sitting silent, and a TERM, INT, or HUP aimed at the
pre-flight takes the whole `timeout`/pytest chain down at once, so
nothing lingers to contend with the next run. A host whose suite
cannot fit the budget runs `msks-preflight --fast` and lets CI's
unit job carry the suite:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-preflight
```

### Build outputs

The release artifacts each build on their own store path,
without evaluating or building the others:

```bash
devenv build outputs.server        # msksd and the msks CLI/TUI, one closure
devenv build outputs.guest-image-debian  # the Debian workspace image archive
devenv build outputs.guest-image-nixos  # the NixOS workspace image archive
```

`outputs.server` is one closure over the one wheel
(`nix/msks-pkg.nix`). The wheel installs every console script, so
the closure carries `msksd` and the client commands (`msks`,
`msks-term-popup`) together (#793). The same outputs build from
the flake with plain nix (no devenv in the environment) against
the same pinned nixpkgs (flake.lock and devenv.lock pin the same
revision, so each flake attribute is the same store path its
`devenv build` twin builds):

```bash
nix build .#server .#guest-image-debian .#guest-image-nixos
```

### Wheel installs

The msks wheel is pure Python on every platform: nothing
compiles at install time. Egress consent is the one runtime
library need: the daemon's vendored NFQUEUE binding loads
`libnetfilter_queue.so.1` by soname, so a daemon host with
interactive egress carries the runtime package
(`libnetfilter-queue1` on apt, `libnetfilter_queue` on dnf and
pacman, `libnetfilter_queue1` on zypper, `libnetfilter_queue` on
apk). A host without it boots workspaces without egress and
refuses an egress boot by name. `msksd doctor` gives the package
for the detected package manager when the load fails.

### VM guest assets

The workspace guest is **Debian 13 (trixie)**, straight from Debian's
official genericcloud cloud image: systemd as PID 1, apt,
cloud-init, and Debian's own kernel, initrd, and modules, booted
directly (no BIOS/UEFI) by cloud-hypervisor. The image is pinned by
its dated cloud.debian.org URL and sha512, and the build turns it
into the msks boot contract (`vmlinux` (Debian's bzImage,
`CONFIG_PVH=y`), `initrd`, a pristine ext4 base rootfs, and
`guest-manifest.json`) with a small overlay of msks systemd units
(vsock console, serial autologin, the `/home` mount, the cloud-init
dropins that pin NoCloud and keep cloud-init off the guest's
networking). Extraction is fully unprivileged:
qemu-img convert, partition slice, `debugfs rdump`, `mke2fs -d`.
Measured boot on bare-metal KVM: the vsock shell prompt at ~2.8s,
the serial login prompt at ~7.5-8.6s against a <5s
interactive goal.
Root writes persist through the per-workspace overlay, and
`/home` is the workspace's own ext4 volume; `apt` reaches the
upstream through the workspace's egress NIC, served by the
daemon's consent stack whenever the daemon holds CAP_NET_ADMIN.
The repack runs under
fakeroot so the image is root-owned with sane password-file modes,
and the setuid binaries the workspace user's sudo needs pass
through the same fakeroot session as uid-0 inodes.
Stopping a workspace presses the guest's power button
(`vm.power-button`): the guest's systemd-logind runs the clean
poweroff that flushes its persistent disks. The button is the ACPI
event on x86_64 and the device-tree gpio key on arm64. On arm64
cloud-hypervisor's pulse is one-way (#826): every re-press is a
no-op, and the deadline carries a stop whose first press was lost.

Every step of the build runs inside the repo on any Linux host with
nix:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-build-guest
```

The artifacts (plus a `guest-manifest.json` describing them and the
boot cmdline) are written to `.devenv/state/guest/` (relocatable
with `GUEST_DIR`). Boot one interactive VM from them with:

```bash
msks-demo-vm
```

It attaches the guest's serial console to your terminal
(`poweroff -f` inside the guest or Ctrl-C stops it) and leaves
`ch-remote` reachable on the printed API socket path.

Boot tests self-provision: when `.devenv/state/guest/` holds built
artifacts and
`/dev/kvm` is usable, the smoke tests find them without any exported
variables (`TEST_VMLINUX` / `TEST_INITRD` /
`TEST_ROOTFS` / `TEST_CMDLINE`
keep precedence when you do export them). When the
artifacts were never built, or `/dev/kvm` is missing or not accessible
to your user (add yourself to the `kvm` group,
`users.users.<name>.extraGroups = [ "kvm" ];` on NixOS, then
re-login), the smoke tests skip themselves.

### The NixOS host module test

The module's VM lane (#1256), the twin of `checks.module`'s
evaluation. A NixOS VM boots under the test framework's QEMU, the
module's unit starts inside it, and a workspace with a host share
boots over the shared socket:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- nix build -L .#checks.x86_64-linux.host
```

The workspace's microvm runs first-level inside the test VM, over
nested KVM. The host you build on needs `/dev/kvm` whose guest can
nest. Intel hosts need `kvm_intel nested=Y`, which is the kernel
default. The CI runners' `/dev/kvm` nests. The standard Linux
runner pool draws Intel and AMD CPUs at random. On an AMD draw the
workspace's microvm runs at a small fraction of its Intel speed,
and the check cannot finish inside the job's time limit. The
workflow refuses an AMD draw before the build and asks for a rerun
(#1266). The runner is itself a cloud VM. On CI this lane's microvm
runs one level deeper than a local build or a smoke lane's
workspace. The test VM adds that level between the runner and the
microvm. No smoke run has hung the way this lane's AMD draws did.
The lane builds the Debian
guest archive as an input, so a first run after a guest input changes
builds it.

On the self-hosted pool the lane holds a pool-wide slot (#1400).
Only one `host-module` job runs at a time, whatever refs pushed
the runs, and a job that arrives while another holds the slot
waits in line. The job prints the runner's memory numbers beside
the build: the host's `/proc/meminfo`, the load average, and the
runner container's cgroup limit. When a kill takes the nix
builder, the build log ends at "builder failed due to signal 9",
and the retry runs as its own job in a fresh container (#1412).

The kill is not the OOM killer. A `bpftrace` trap on the pool
host caught it. When any nix build on the host finishes a
derivation, nix forks a helper running as that build user, and
the helper sweeps the user's leftover processes with
`kill(-1, SIGKILL)`. The pool containers run `systemd-nspawn`
without user namespaces, so a container's `nixbld` users are the
host's, and the sweep reaches the live CI builder under the same
uid. The recorded kills left tens of GB free, no OOM record in
the host kernel journal, and load averages from 2.7 to 37 on 72
cores. The lane's first retry ran inside the same job. It
restarted the builder, and the second builder died to the same
sweep. One retry died within the second; the other lasted three
seconds. A fresh container starts later and keeps nothing from
the failed attempt. A red check whose log holds no such kill
stays red. The retry answers a failed environment, not a failed
tree. The durable fix is uid isolation between the host's and the
containers' build users, and it is filed against the pool host's
NixOS config ([mcdonc/.nixconfig#7][nixconfig-uid]).

[nixconfig-uid]: https://github.com/mcdonc/.nixconfig/issues/7

The slot covers this lane's own jobs only. The dispatched pool
lanes still share the host. The nested-VM profile runs the same
check under its profilers. The bench boots one test VM. A smoke
dispatch can be forced onto the pool. A probe dispatched beside
this lane can still exhaust the host's memory the same way.

### The NixOS host TCP listener test

The TCP-listener lane (#1269), the sibling of the socket lane
above. Two NixOS VMs boot: the module's daemon on one, serving the
TCP listener alone with the CA it generates, and a client-only
host on the other, connecting over `programs.msks` with a token
file:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- nix build -L .#checks.x86_64-linux.host-tcp
```

No workspace boots, so the lane needs no nested KVM. It runs on any
Linux build host and on every CI runner class. A Mac dev host
cannot build it locally, the same way it cannot build the socket
lane. The lane asserts the unit's
fail-closed wait for its secrets file, the port open through the
host firewall, a token-authenticated client, a wrong token refused
with the daemon's own message, and a client that does not trust the
daemon's CA refused at the TLS handshake. The mutation that removed
the module's `openFirewall` rule left `checks.module` green and
failed this lane, which is the break class the lane exists to catch.

### Running the daemon (msksd)

```bash
devenv --quiet -O dotenv.enable:bool false shell --
MSKSD_STATE_DIR=/tmp/msksd MSKSD_BOOTSTRAP_TOKEN=dev-secret MSKSD_PORT=8660 msksd
```

- **Trust**: with no `MSKSD_TLS_CERT`/`MSKSD_TLS_KEY`, msksd generates a
  self-signed CA + certificate into the state dir on first run and logs the
  CA fingerprint: pin it on first connect (trust-on-first-use, like SSH).
  The CA key lives beside the database under the state dir.
- **First credential**: `MSKSD_BOOTSTRAP_TOKEN` seeds one bearer token,
  inserted once when absent; it is visible in the process environment to
  the same user (acceptable for a single-user local daemon; unset it after
  minting real tokens). `--no-tls` serves plain HTTP for development.
- **Events**: `wss://host/api/v1/events` streams the daemon's
  published frames: workspace lifecycle transitions (`workspace.created`,
  `workspace.removed`, `workspace.status`, `workspace.mounts`,
  `workspace.resized`), proxy transitions, secret and consent events. The
  websocket handshake authenticates with the same
  `Authorization: Bearer` header the REST surface uses, so
  the token never appears in a URL. Uvicorn's access log prints
  request lines (method, path, query) and not headers, so turning
  it on (`MSKSD_ACCESS_LOG=true`) does not persist credentials. A
  bad token closes the websocket with code 4401.
- **Rotating the bootstrap token**: setting `MSKSD_BOOTSTRAP_TOKEN` to a
  new value _adds_ a token; the previous bootstrap credential stays valid
  until revoked via the API.
- **Config file**: settings also live in a YAML file: `msksd --config
/path/to/msksd.yaml` reads exactly that file, `--config=none` reads env
  vars only, and a bare `msksd` reads `/etc/msks/msksd.yaml`, or
  `$MSKSD_CONFIG_DIR/msksd.yaml` when that variable is set (the dev
  shell sets it to the repo root). A missing file reads env vars and
  defaults; `msksd` writes no file itself. Env vars override the file;
  see `docs/config.md` for the key-by-key reference.
- **Schema**: the SQLite database is created and upgraded by Alembic at
  startup (inside the package: `msks/migrations`).

### The dev daemon (the default `processes up`)

msksd runs FIRST-LEVEL on the dev host (cloud-hypervisor on the
real `/dev/kvm`, per-VM taps, the egress consent stack in the host
kernel) through the `msks-caps` capability wrapper the host's
NixOS config installs. `devenv processes up` runs it attached in
the foreground (Ctrl-C stops it, workspaces get their stop cycle);
`msks-dev` runs the same script by hand in a terminal. Each
worktree state dir (`.devenv/state/msksd`, `MSKSD_STATE_DIR`
relocates) seeds its own bootstrap token, API port, and
port-derived egress subnet, so concurrent worktrees run one daemon
each; a state-dir lock refuses a second daemon on the same catalog.
The client presets below land in every devenv shell. (An older
hand-run flow without KVM, `msks-dev-ready`, still exists for
API/client-only work:)

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-dev-ready
export MSKSD_STATE_DIR="$PWD/.devenv/state/msksd" MSKSD_BOOTSTRAP_TOKEN="$(cat .devenv/state/msksd/bootstrap-token)"
msksd &                                    # serves https://127.0.0.1:8660
MSKSC_URL=https://127.0.0.1:8660 MSKSC_CAFILE=$PWD/.devenv/state/msksd/msks-ca.pem \
  MSKSC_TOKEN="$(cat .devenv/state/msksd/bootstrap-token)" msks ls
```

The state lives in `.devenv/state/msksd/` (TLS CA, bootstrap token,
sqlite catalog, workspace volumes). The dir honors `MSKSD_STATE_DIR`:
export it before `msks-dev-ready` to relocate it, as an absolute
path. The script anchors a relative value below the repo root while
the daemon resolves one against its own CWD, so only an absolute
value moves both to the same place.
Gitignored but NOT disposable-clean: `git clean -xfd` deletes all
of it, along with the dev daemon's personal `msksd.yaml` at the
repo root. Egress (and `msks ssh`, whose forwards travel
the egress NIC) needs `CAP_NET_ADMIN`: the dev host's
wrapper grants it, so egress workspaces run first-level; on a host
without the grant a workspace created without `--no-egress`
refuses to start (the 503 gives `MSKSD_EGRESS_ENABLED`, and the
fix is `--no-egress` or the host config in `nix/module.nix`).
Daemon edits restart with Ctrl-C and re-run (`--reload` restarts
on tree change).

Known quirk: cloud-hypervisor v52 rejects writes to sector 0 on
disks without an explicit `image_type` (a QCOW2 misdetection
guard), which breaks any guest writing an ext4 superblock: every
disk the daemon creates declares `image_type: Raw`.

### The image catalog

Images are plural: msksd holds a catalog under
`<state_dir>/images/`, every registered archive keyed by content
hash, with the boot files unpacked once per hash (workspace
launches never unpack anything). The whole `/api/v1` surface is
[its own chapter](api.md); these curls are the import and list
forms:

```bash
curl -sk -H "authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"source": "/nix/store/...-msks-guest/workspace-debian-13.6.tar.zst"}' \
  https://127.0.0.1:8660/api/v1/images        # import
curl -sk -H "authorization: Bearer $MSKSC_TOKEN" \
  https://127.0.0.1:8660/api/v1/images        # list (name/version/hash/default)
```

A workspace create selects an image by reference: `"image":
"debian:13.6"` (or a bare `name` for its newest version, or a
hash); with no image and no explicit artifacts the designated
**default** resolves. The first import becomes the default;
`MSKSD_DEFAULT_IMAGE` points the daemon at an archive to import on
first boot, and the dev daemon seeds it from its state dir's
`default-image` symlink (`msks-build-guest-archive` converges it),
so a bare `POST /workspaces` works on a fresh daemon with nothing
else imported. Explicit `kernel`/`rootfs` fields still win over
the catalog (the shape the tests and dev flows use).

### The client CLI (`msks ls`, `msks create`, `msks start`, `msks stop`, `msks rm`)

The client also covers the non-interactive half of the operator flow:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks ls
devenv --quiet -O dotenv.enable:bool false shell -- msks create my-workspace --start
```

`msks ls` prints one line per workspace (name, id, status, image
hash, host); `--json` prints one JSON document for scripting. A
workspace carries two identity fields: the name you choose
at create (the label every command addresses it by) and the id the
daemon mints, immutable and never reused, keying the artifact
paths and the client caches; either reference reaches the same
workspace.

`msks create` POSTs the same body the API accepts: `--image`
picks a catalog reference, `--cpus`/`--mem-mib`/`--root-mib`/
`--home-mib` size the VM, `--user-data` attaches a first-boot
provisioning script (a cidata seed disk the guest's
provisioner runs once), and explicit `--kernel`/`--rootfs` (with
optional `--initrd`, `--cmdline`) bypass the catalog. `--start`
boots the workspace right after creating it, so `msks create ws
--start` then `msks console ws` is the two-step path from nothing
to a shell. `msks start <ws>` boots an existing workspace later,
`msks stop <ws>` powers one off (a graceful, deadline-bounded
shutdown; the data survives), `msks rm <ws>…` deletes one or more
workspaces together with their persistent root overlay and
`/home` volume, `msks console <ws>` boots one itself when the
daemon reports it as not running (a notice prints on stderr while
the boot runs), and `msks home export/import <ws>` moves the whole
`/home` volume through the daemon for backup, migration, and
seeding. All commands use the same
`MSKSC_URL`/`MSKSC_TOKEN`/`MSKSC_CAFILE` environment as `msks
console`; failures (unreachable daemon, timed-out request, bad
token, API or validation errors) print one readable line instead
of a traceback. See `docs/cli.md` for the full command and
environment reference.

### Workspace egress networking

Workspaces are networked from creation, and the whole path lives
in the daemon's own net stack. `msks create ws`, or a bare `"id"`
on the API, boots with egress; `msks create ws --no-egress` (or
`"egress": false`) boots NIC-less:

```text
workspace VM ──virtio-net──► per-VM tap ──► per-VM nftables chain
                                                │  guest → uplink: accept
                                                ▼
                                     NAT (masquerade) → host uplink
```

The daemon is the guest's only DHCP server and resolver: each
egress workspace gets a dedicated /30 from `MSKSD_EGRESS_SUBNET`,
a DHCP offer that gives the tap as gateway and resolver, a small
DNS forwarder on that resolver, and NAT out the host's uplink
(`MSKSD_EGRESS_UPLINK`). Everything derives deterministically from
the workspace id, so stop/start cycles rebuild the same network;
stop and delete tear the tap, chain, and services down again. The
guest side is just the image's DHCP client (systemd-networkd +
resolved in the overlay); a workspace without egress presents no
NIC, on every backend.

Egress arms while `MSKSD_EGRESS_ENABLED=true` and the daemon holds
`CAP_NET_ADMIN`: the dev host's wrapper grants the capability, and
`nix/module.nix` does the same for a deployment host. A daemon
that cannot arm the plumbing still serves everything else, and an
egress workspace refuses to boot with the cause given (boot those
with `--no-egress`). See `docs/networking.md` for the full reference.

### The docs site

The documentation builds into a static site (the same build the
`Deploy Docs` workflow publishes to GitHub Pages on every push to
`main` and every release tag). Preview it locally. The preview
serves whatever the checkout holds (the current branch's docs, so
edits review against the tree that will ship), and while it runs,
every edit to the chapters or the site config re-renders the open
tab in realtime:

```bash
devenv shell
msks-docs              # serves http://127.0.0.1:8923/ live
```

`DOCS_SERVE_PORT` relocates the port. The chapters live under
`docs/`; the TUI chapter's screen renderings regenerate with
`RENDER_DOCS_SCREENS=1 pytest -q
src/msks/tests/test_render_docs_screens.py`.

The GUI chapter's screenshots, `docs/screens/gui-*.png`, come
from `scripts/gui_screens.py`. Run it from the devenv shell on a
Linux host (#1172):

```bash
devenv --quiet shell -- python scripts/gui_screens.py
```

The script writes its own fontconfig file and points
`FONTCONFIG_FILE` at it. The file lists one directory,
`GUI_SCREENS_FONT_DIR`, which `devenv.nix` exports as the DejaVu
package the devenv lock pins. The window's chrome resolves to
DejaVu Sans from that directory. The terminal keeps the wheel's
bundled JetBrains Mono. The host's own fonts take no part, and a
Linux host needs no font package or system setting beyond the
shell. The script stops with one line when the variable is unset.
A second run on the same host reproduces the committed pixels,
except the events tab's clock stamps and the terminal child's
output, which may differ between runs. The session's platform
theme, style engine, scaling, and plugin path stay out of the
capture. Once the application stands, the script checks that the
font database holds the DejaVu faces alone and that the chrome
resolved to DejaVu Sans. A directory without the face, a
fontconfig file that did not parse, and a macOS host all stop the
run there. Qt reads CoreText on macOS. The committed captures come
from a Linux host. Re-render them from one too.

### The repository signing key

The apt repository's tree carries two signatures every host
verifies: `InRelease` (a cleartext-signed copy of the `Release`
file) and `Release.gpg` (a detached signature). The dnf
repository's tree carries one: `repomd.xml.asc` (a detached
signature over `repomd.xml`). One dedicated key makes them all —
a host that registers both repositories imports one key. The
public half is committed at
`bootstrap/msks-release-key.asc` and served from the docs site's
root, `https://mcdonc.github.io/msks/msks-release-key.asc`, a
URL that never moves across the versioned doc directories the
docs deploy writes. The private half lives only as the GitHub
Actions secret `MSKS_APT_SIGNING_KEY` (the name is apt-era; it
signs both trees) and never lands in the
repository.

`scripts/apt-sign.sh` signs every `dists/*/Release` under a
tree, and `scripts/rpm-sign.sh` signs a dnf tree's `repomd.xml`.
Each reads the key from the secret, or from `--key-file` for
a build in hand, and imports it into a throwaway GPG home the
run removes on exit, so the signing never touches the agent's
own keyring. The `Repository signing key` workflow proves the
machinery secret-free on every change and proves the secret
against the
committed public half on every push to `main`: until the secret
exists the lane skips with a step summary note, and once it is
set a disagreement between the halves turns it red.

A host imports the published key into its keyring store:

```bash
curl -fsSL https://mcdonc.github.io/msks/msks-release-key.asc \
  | gpg --dearmor -o /usr/share/keyrings/msks-archive-keyring.gpg
```

**Generating the key.** The first key already exists. The same
steps serve a fresh generation or a rotation: build the pair in
a throwaway home, commit the public half, and set the secret to
the private half. Nothing below touches your own keyring.

```bash
cd <a checkout of this repository>
export GNUPGHOME=$(mktemp -d)
gpg --batch --pinentry-mode loopback --passphrase '' \
  --quick-generate-key "msks apt repository <chrism@plope.com>" \
  rsa3072 sign never
gpg --export --armor > bootstrap/msks-release-key.asc
gpg --export-secret-keys --armor > /tmp/msks-private.asc
rm -rf "$GNUPGHOME"
```

Set `MSKS_APT_SIGNING_KEY` to the content of
`/tmp/msks-private.asc`, then delete the file. Run the
`Repository signing key` workflow (dispatch it from the Actions
tab) to
prove the secret against the committed public half: its
`signing` job signs a stub tree with the secret and verifies the
signatures against `bootstrap/msks-release-key.asc`.

**Rotating the key.** Generate a new pair with the same steps
and commit the new public half beside the old one, keeping the
old file in the tree for a cycle: a host that imported the old
key keeps verifying the tree it already has while hosts update
at their leisure. Switch `MSKS_APT_SIGNING_KEY` to the new
private half, and re-run the `Repository signing key` workflow until
the lane is green over the new pair. After a release cycle with
no reports, drop the old public half from the tree in the same
commit that removes it from the published site.

### The workspace LLM proxy

Each workspace's tap carries its own proxy service when the daemon
is configured for it: an OpenAI-shaped proxy (`/v1/models`,
`/v1/chat/completions`, streaming included) served by msksd at
`MSKSD_LLM_PORT`, admitted by that workspace's input chain from
that tap only, and authenticated by a per-workspace credential the
first-boot seed plants (`/etc/msks/llm.token` plus the
`MSKSWS_BASE_URL`/`MSKSWS_API_KEY` exports). Provider credentials
live host-side: `MSKSD_LLM_MODELS` entries with `file:`/`cmd:`
secret indirection, a single `*` entry for single-upstream
passthrough, any other list through the litellm router. See
`docs/llm.md`.

### Developing msks inside a workspace

The dev-workspace bootstrap seed turns a pristine Debian workspace
into an msks development environment over the workspace's own
egress NIC. One create with the seed and egress is the whole of
the setup: the image catalog serves the pristine Debian base
unchanged:

```bash
msks create dev --egress --user-data scripts/dev-workspace.sh \
  --mem-mib 8192 --root-mib 20480   # the in-guest suite's budget
msks start dev   # first boot provisions; later boots resume
```

Cloud-init runs the seed once per overlay lifetime: it installs
uv (which fetches its own Python 3.14), clones the repo, and runs
`uv sync`, all into the persistent root overlay, so stop/start
cycles keep it and a factory reset re-provisions from the same
seed. Every step checks before doing, so re-running the script is
a no-op. Progress is guest-observable in
`/root/.msks-bootstrap/state` (the running step name, then `done`),
so `msks console` into a booting workspace shows where setup
stands. The suite runs inside the guest the way the `unit-tests`
task runs it: the task's exec line, from the venv uv built:

```bash
msks console dev
uv run python -m pytest src/msks/tests -v -n auto
```

devenv and nix remain an optional developer comfort inside the
guest, off the seed's critical path: building them there exercises
upstream toolchains for tens of minutes and gigabytes and tests
nothing msks owns.

The seed's downloads (PyPI, uv's Python builds, the git remote)
all travel the egress NIC the daemon serves. The end-to-end proof
is the opt-in root smoke `test_local_dev_workspace_bootstrap`
(`TEST_EGRESS=1`). A baked dev image (the same substrate the
guest build uses) remains an optional cold-start accelerator on
top of the seed, not a prerequisite.

The workspace's whole `/home` also moves through the daemon:
`msks home export dev` streams the volume to the client's machine
(backup, or migration to another daemon), and `msks home import`
restores or seeds one from an exported image:

```bash
msks stop dev
msks home export dev - | gzip > dev-home.ext4.gz   # whole-home backup
```

Day-to-day code in and out travels the workspace's own egress
(git remotes, substitutes) and the forward seam (`msks ssh`, and
`msks rsync -av ./src/ dev:src/` for file copies, with no
setup beyond the client environment).
Outbound, the push carries its own credentials: logging in through
the forward with `-A` delivers the operator's ssh agent into the
workspace, so a `git push` from inside authenticates to any remote
over the egress NIC with nothing stored in the image or the seed
(the loop and its proof, `test_local_egress_git_out`, are in
`docs/networking.md`).
See `docs/storage.md` for the byte-stream endpoints and their
contract.

### The workspace console (`msks console`)

An interactive shell in a running workspace, from any host that can
reach the daemon:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks console my-workspace
```

A devenv shell presets `MSKSC_URL`/`MSKSC_TOKEN`/`MSKSC_CAFILE`
from the worktree's dev-daemon state; an outside shell exports the
same trio by hand (the URL from the daemon's log line, the token
and CA from `.devenv/state/msksd/`).

The client speaks the daemon's console websocket
(`/api/v1/workspaces/{id}/console`): TLS plus bearer token, the
same authentication as the REST surface, with the token on the
query string (like `/api/v1/events`). Ctrl-] detaches (Ctrl-C and
Ctrl-D reach the guest); pressing Ctrl-] twice quickly sends one
literal Ctrl-] to the guest instead (see `docs/cli.md`). The
session ends cleanly when either side closes.
Detaching leaves the workspace running; the shell process inside
the guest exits when the stream closes.

Transport, in the preferred vsock-first shape:

- The workspace VM boots with a virtio-vsock device whose host side
  is a unix socket cloud-hypervisor **listens** on
  (`<state>/vms/<id>/vsock.sock`). The daemon's proxy connects,
  sends `CONNECT 1023\n`, reads the `OK <port>\n` reply, then
  pumps raw bytes both ways: no framing; backpressure is
  websocket/TCP flow control.
- The guest loads `vmw_vsock_virtio_transport` (systemd-modules-load)
  and runs `msks-console.service`: the msks console helper
  (`/usr/bin/msks-console-helper`, a static binary the image builds
  from `src/console-helper`), restarted by systemd if it dies. The
  helper owns the vsock listener, accepts host-originated
  connections only, and each connection negotiates the identity
  prelude: the daemon sends the requested user, the client
  terminal's size and TERM, and the helper answers `MSKS OK
<user>` (or a named refusal) before exec'ing that user's login
  shell on a fresh pty. The pty is a plain canonical terminal:
  ISIG, ONLCR, ECHO, and ICANON all on. Ctrl-C generates SIGINT in
  the guest, output arrives CRLF-terminated, and the line
  discipline echoes and edits input for programs that read stdin
  directly. The shell's TERM comes from the client's terminal, so
  readline engages and provides line editing and history while it
  is active; a TERM=dumb client gets readline off. The
  session's user is **root** by default; `msks console --user
<name>` requests the image's workspace user (users the image
  does not serve are refused by name).
- The guest pty is created at the client terminal's size (not a
  fixed 0x0): the console request carries the geometry at connect,
  and the pty keeps that size for the session's life. The console
  stream is a raw byte pipe by design, so a window resized mid-session does not reach it:
  reconnect for a new size, or use an ssh session through the
  forward, where ssh's window-change channel resizes the pty live. If console resize ever returns to the queue, it
  starts with a control-channel decision: a dedicated vsock
  control port, or another design that keeps the stream raw.
- `MSKSC_CAFILE` pins the daemon certificate for verification when
  you have it (the dev daemon writes `msks-ca.pem` into its state
  dir on first serve). Without it the client proceeds with
  certificate verification off and says so on stderr; the CA
  fingerprint the daemon logs at startup is the cross-check.

### The VZ virtiofs hardlink landmine

The macOS host-share design passes host folders to
workspace guests over virtiofs twice, and the first hop (Apple's
VZ virtiofs server) carried a known instability through macOS 14:
creating a hardlink sometimes renumbered the original file's
synthetic inode, and the Linux guest's dentry cache went stale
(`link()`/`stat()` returning `ENOENT` for files that exist). Docker
Desktop answered with a private `fs/fuse` patch in its VM; the
patch never mainlined. The decision for msks: **the msksd VM keeps
the stock Debian kernel**. The instability is no longer
reproducible on macOS 15 per the upstream report, and the suite
runs clean on macOS 27; the unstable releases sit below the macOS
floor the feature needs anyway (Lima refuses nested
virtualization, which workspaces require, on older macOS). No
stock-kernel mount knob exists that approximates the patch. And
UTM shares the same VZ server on its Apple backend, while its
QEMU backend's only POSIX-filesystem transport is 9p (directory
sharing there is SPICE WebDAV or 9p), the transport every msks
Lima template keeps out (`mountTypesUnsupported: [9p]`, a
deliberate msks choice Lima's default does not make; the suite
ships its own template). The evidence, the re-run procedure, and
the escape hatch (the Docker patch carried in a custom kernel,
should a future macOS regress) live in the suite's README under
`scripts/vz-hardlink-repro/`; re-run the suite on new macOS
releases before shipping rw shares.

### The two-hop virtiofs landmine

The second hop of the host-share design, the msksd VM
exporting a VZ virtiofs mount into workspace VMs through
virtiofsd, is territory no shipping product covers (NFS-serving
a virtiofs mount is broken upstream). The
`scripts/hop2-virtiofsd-suite/` rig builds the real stack (a
nested cloud-hypervisor guest whose virtiofs share is the outer
VM's rw virtiofs mount) and runs the seven workloads. All pass on stock Debian
(virtiofsd 1.13.2, cloud-hypervisor v54, macOS 27): listings are
byte-identical across the hop, link/unlink churn is clean, inodes
from hop 1 pass through verbatim, a 40k-file tree leaves virtiofsd
holding 6 fds, a mid-write kill of the daemon and VMM leaves
every file that landed complete, and cross-writer file visibility
stays in the milliseconds once a responder is live (the first
response after publishing one runs ~1.5s while the guest consumes
its command).

Two findings shape the design: cloud-hypervisor's
userspace vhost-user master is what makes hop 2 possible on the
stock kernel (Debian's cloud kernel builds no `/dev/vhost-vfs`, so
a QEMU-shaped hop 2 would need a custom kernel), and ownership
collapses to root across both hops (macOS uid 501 → 0 → 0), which
the single-writer contract already covers. The suite's README
carries the evidence table, the re-run procedure, and the
marker-file protocol for cross-VM signaling on a share.
