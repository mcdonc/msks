# The macOS app

The macOS app carries the whole client in one download: the GUI
window, the `msks` CLI, and everything the first run needs to
create the daemon's VM. The app needs an Apple Silicon Mac (M3
or newer) with macOS 15 or newer. The first run's host check
refuses an older chip and prints the one it found.

The app installs msks by itself. The bundle carries every piece
the setup runs: its own `limactl`, the VM template, and the
daemon's wheel. The [two install shapes](#the-two-install-shapes)
section below puts the app beside the shell tool and says which
one to pick.

## The two install shapes

You install msks on a Mac one of two ways: the app, or the
shell tool `msks-setup-macos-host`. The table puts them side by
side.

|                    | The app                                                 | The shell tool                                                          |
| ------------------ | ------------------------------------------------------- | ----------------------------------------------------------------------- |
| You get it from    | the release page's `msks-<version>-macos-arm64.app.zip` | `uvx --python 3.14 --from msks msks-setup-macos-host`                   |
| Homebrew           | not needed: the bundle carries its own `limactl`        | required: the tool installs Lima and the dictation engines through brew |
| sudo at install    | never                                                   | once, to create `/opt/msks`                                             |
| Where it lives     | `~/Library/Application Support/msks/`, per-user         | `/opt/msks/venv`, shared by every account                               |
| The `msks` command | the onboarding's offer: two shims at `~/.local/bin`     | brew-prefix links into `/opt/msks/venv/bin`                             |

Pick the app to run msks on your own Mac: the download is the
whole install. Pick the shell tool to share one install across
accounts, or to script the setup.

The two shapes share one msksd VM (`~/.lima/msksd`) and one
client config (`~/.config/msks/msks.yaml`). An existing shell
install stays as it is: the app never touches `/opt/msks`. The
[installation
chapter](installation.md#macos-on-apple-silicon-hosts)
documents the shell path in full.

## Getting the app

Every release publishes the bundle beside the wheels. Open [the
releases page](https://github.com/mcdonc/msks/releases) and take
`msks-<version>-macos-arm64.app.zip` from the newest release's
asset list. The same list carries `SHASUMS`, which holds the
zip's sha256 line. Check the download against it from a
terminal, comparing the printed digest with the zip's line:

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
the terminal command's row stands down. Its note prints the
remedy: move the app to `/Applications`, then re-open the setup
through [the connection
picker](gui.md#the-connection-picker)'s **Set up this Mac…**
entry. The shims arrive on that second run. The drag to
`/Applications` keeps every launch on persistent ground.

## The Gatekeeper step

The bundle is ad-hoc signed, without an Apple Developer account
or notarization. Gatekeeper answers the first open with the
unidentified-developer wall. Pass the wall once for this version,
by hand:

1. Double-click `msks.app` once. macOS refuses the open with a
   dialog about an unidentified developer. Close the dialog.
2. Open System Settings, then Privacy & Security. Scroll to the
   notice about `msks.app` and click **Open Anyway**.

The same version then opens with a plain double-click. The wall
returns once per version, since every release is a fresh
download. See [Updating the app](#updating-the-app).

## The first run

Open `msks.app` from `/Applications`. When no daemon answers,
the app opens an onboarding window: one row per setup step, with
each step's output streaming into its row. A failed step shows
its remedy and a **Resume** button. A half-finished setup picks
up where it stopped.

The run does the whole install itself: the msksd VM through the
bundled `limactl`, the daemon inside the VM from the bundle's
own wheel, and the client config under `~/.config/msks/`. The
app's own state goes under `~/Library/Application Support/msks/`.
The operator is never asked for a shell or a password.

One row is an offer with its own checkbox: **the terminal
command**, on by default, writes two shims at `~/.local/bin`
that run the bundle's own CLI entry points. The [terminal
command](#the-terminal-command) section covers them. Another row
is the **login item**, a step the run always takes: it writes a
LaunchAgent that starts the VM at every login, through the app.
The [login-item
section](installation.md#the-apps-login-item) documents its
behavior, including the log file every login start writes.

The first run also downloads the Debian disk image the VM boots,
322 MiB. The [first-run downloads
section](installation.md#what-the-macos-apps-first-run-downloads)
lists what arrives then and what each later workspace image
carries.

When the run finishes, the window closes. The app connects
through the config it wrote, and the workspace list opens.
[Creating a workspace](gui.md#creating-a-workspace) in the GUI
chapter is the next step.

When a working install later breaks, the connection picker's
**Set up this Mac…** entry re-opens the flow. See [the connection
picker](gui.md#the-connection-picker) in the GUI chapter.

## What the bundle carries

The zip holds the client whole: the GUI, the CLI, and the
term-popup, frozen with their dependencies over a bundled Python
3.14. The bundled `limactl` (Lima 2.3.1, under Apache-2.0) ships
with its guest agent, the msksd VM template, and the daemon's
own wheel.

Three things arrive at first use rather than in the zip:

- the Debian disk image the VM boots, pinned by the template
- every workspace image created afterwards, whose contents and
  licenses the [images chapter](images.md) lists
- the dictation engines, downloaded on the first recording after
  the app asks ([dictation](gui.md#dictation))

The first recording asks macOS for the microphone too. The
prompt shows msks's name, and the recording captures once the
microphone is granted.

## The terminal command

The onboarding's offer writes two shims, `~/.local/bin/msks` and
`~/.local/bin/msks-term-popup`, each of which execs the bundle's
own entry point by absolute path. A bare `msks` in any shell then
runs the app's client against the app's daemon:

```console
msks ls
```

A file the app did not write stays at a shim path untouched.
The row shows it as kept, and the `msks` command stays whatever
it was.

The offer's row also prints a line for a shell whose `PATH` lacks
`~/.local/bin`. A GUI process never carries the directory, and
the row prints the line on every run of the setup:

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

The app tells you when a release stands above it. The launch
check reads the latest release from GitHub, and a banner above
the workspace list offers **Download** while a newer one
stands. The Settings tab carries the check's row and a **Check
for updates…** button. The [install
chapter](installation.md#updating-the-app-from-the-app)
documents the flow in full.

The **Download** button fetches the release's zip into your
Downloads folder and reveals it in Finder. A new release is a
new zip either way: drag it over the old `msks.app` in
`/Applications`. The new version shows Gatekeeper's wall once.
Pass it the same way as the first install: every build carries
a fresh ad-hoc signature. The login item keeps working across
the swap: it resolves the app by its bundle identifier, never
by its path. The shims keep working too, since they exec the
same path inside the new bundle.

## Removing the app's install

The Settings page carries a **Remove msks from this Mac…** button.
It opens a window that lists every piece the app created, with
its path and size, before it deletes anything. The [removal
section](installation.md#removing-the-apps-install-from-a-mac)
documents the action in full. `msks.app` itself stays: drag it to
the Trash to finish.
