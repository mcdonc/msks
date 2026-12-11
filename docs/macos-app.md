# The macOS app

The macOS app carries the whole client in one download: the GUI
window, the `msks` CLI, and everything the first run needs to
create the daemon's VM. The app needs an Apple Silicon Mac (M3
or newer) with macOS 15 or newer. The first run's host check
refuses an older chip and prints the one it found.

The app installs msks by itself. The first run needs no terminal,
no Homebrew, and no password. The bundle carries every piece the
setup runs: its own `limactl`, the VM template, and the daemon's
wheel. An existing shell install (`msks-setup-macos-host`) stays
beside it. The two shapes share the same VM and the same client
config. The [installation
chapter](installation.md#macos-on-apple-silicon-hosts) documents
the shell path.

## Getting the app

Every release publishes the bundle beside the wheels. Open [the
releases page](https://github.com/mcdonc/msks/releases) and take
`msks-<version>-macos-arm64.app.zip` from the newest release's
asset list. The same list carries `SHASUMS`, which holds the
zip's sha256 line. Check the download against it from a terminal:

```console
shasum -a 256 msks-<version>-macos-arm64.app.zip
```

Unzip the file. The zip holds `msks.app` at its root and is about
97 MB.

## The drag to Applications

Drag `msks.app` into `/Applications` before the first open. An
app opened straight from the download folder can run from a
read-only copy that macOS builds for it. That copy vanishes when
the app quits, and the app records nothing from it. On such a run
the terminal command's row stands down and prints the remedy:
move the app and open it again. The drag to `/Applications` keeps
every launch on persistent ground.

## The Gatekeeper step

The bundle is ad-hoc signed, without an Apple Developer account
or notarization. Gatekeeper answers the first open with the
unidentified-developer wall. The wall is passed once, by hand:

1. Right-click `msks.app` and choose **Open**. The dialog that
   follows offers an **Open** button. Click it.
2. Or open System Settings, then Privacy & Security. Scroll to
   the notice about `msks.app` and click **Open Anyway**.

Every later open is a plain double-click.

## The first run

Open `msks.app` from `/Applications`. When no daemon answers,
the app opens an onboarding window: one row per setup step, with
each step's output streaming into its row. A failed step shows
its remedy and a **Resume** button. A half-finished setup picks
up where it stopped.

The run stands the whole install. It creates the msksd VM through
the bundled `limactl`, installs the daemon inside the VM from the
bundle's own wheel, and writes the client config under
`~/.config/msks/`. The app's own state goes under
`~/Library/Application Support/msks/`. The operator is never
asked for a shell or a password.

Two rows are offers with their own checkboxes:

- **The terminal command**, on by default, writes two shims at
  `~/.local/bin` that run the bundle's own CLI entry points. The
  [terminal command](#the-terminal-command) section covers them.
- **The login item** writes a LaunchAgent that starts the VM at
  every login, through the app. The [login-item
  section](installation.md#the-apps-login-item) documents its
  behavior, including the log file a silent failure writes.

The first run also downloads the Debian disk image the VM boots,
322 MiB. The [first-run downloads
section](installation.md#what-the-macos-apps-first-run-downloads)
lists what arrives then and what each later workspace image
carries.

When a working install later breaks, the connection picker's
**Set up this Mac…** entry re-opens the flow. See [the connection
picker](gui.md#the-connection-picker) in the GUI chapter.

## What the bundle carries

The zip holds the client whole: the GUI, the CLI, and the
term-popup, frozen with their dependencies over a bundled Python
3.14. The bundled `limactl` (Lima 2.3.1, under Apache-2.0) stands
beside its guest agent, the msksd VM template, and the daemon's
own wheel.

Three things arrive at first use rather than in the zip:

- the Debian disk image the VM boots (322 MiB, pinned by the
  template)
- every workspace image created afterwards, whose contents and
  licenses the [images chapter](images.md) lists
- the dictation engines, whose first recording asks before it
  downloads anything ([dictation](gui.md#dictation))

## The terminal command

The onboarding's offer writes two shims, `~/.local/bin/msks` and
`~/.local/bin/msks-term-popup`, each of which execs the bundle's
own entry point by absolute path. A bare `msks` in any shell then
runs the app's client against the app's daemon:

```console
msks ls
```

A file already standing at a shim path that the app did not write
is kept and shown as kept. The app never overwrites it.

When `~/.local/bin` is not on the shell's `PATH`, the offer's row
prints the line to paste into the shell profile:

```console
export PATH="$HOME/.local/bin:$PATH"
```

The app never edits the profile itself.

The GUI is self-sufficient without the command. The CLI is also
reachable through the bundle's own binary, without the shims:

```console
/Applications/msks.app/Contents/MacOS/msks --cli ls
```

A terminal the GUI opens runs the same client over the same
config as the `msks` command.

## Updating the app

A new release is a new zip. Drag the old `msks.app` to the Trash
and put the new one in `/Applications`. The login item keeps
working across the swap: it resolves the app by its bundle
identifier, never by its path. The shims keep working too, since
they exec the same path inside the new bundle.

## Removing the app's install

The Settings page carries a **Remove msks from this Mac…** button.
It opens a window that lists every piece the app created, with
its path and size, before it deletes anything. The [removal
section](installation.md#removing-the-apps-install-from-a-mac)
documents the action in full. `msks.app` itself stays: drag it to
the Trash to finish.
