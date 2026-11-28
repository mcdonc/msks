# First run

After the installation process has resulted in a running `msksd` system
service, it's almost ready to use. But you need to supply your ssh keypair and
import at least one image used as a base for workspace creation before you can
successfully create one.

## Make sure it's running

Before trying to connect to `msksd` via the client, make sure it's running.

On Linux, to see status and log output (the daemon runs under the `msksd`
account as a systemd system service):

```bash
  systemctl status msksd
  sudo journalctl -u msksd -f            # follow the daemon's log
```

On macOS, do the following (the daemon runs inside the Lima VM, as a
systemd system unit):

```bash
  limactl shell msksd -- systemctl status msksd
  limactl shell msksd -- sudo journalctl -u msksd -f   # follow the daemon's log
```

When msksd is first started on Linux (or within the Lima VM that runs Linux on
Mac), it creates a state dir (`~/.local/state/msksd` under the daemon account's
home on a dev daemon; `/var/lib/msksd` under the system unit). Its
`msksd.yaml` config file is `/etc/msks/msksd.yaml`: the host setup tools write
it as a commented template, and a daemon that finds no file runs on
environment variables and defaults (see [Configuration](config.md)).

The unix listener binds `/run/msks/msksd.sock` under the system unit. Same-host
clients in the `msks` group connect through it on peer-credential
authentication, with no token. A remote can, if
configured, contact a TLS/https listener with a bearer token. That's how it
works on macOS.

With the host prepared and an image imported, invoking
the `msks` (the client) as a member of the `msks` group will find the socket.

## The key files

You need to configure an ssh key before msksd/msks will work properly.

Every workspace msks uses your public ssh key as the workspace's operator
identity.

Every `msks ssh` and `msks rsync` session uses your private half.

`msks` also allows you to manage secrets for workspaces. The same ssh key
locks workspace secrets on the daemon: values a workspace needs at runtime are
sealed under the identity, and the client unlocks them with the private half
again.

The client names the key in its YAML file
(`~/.config/msks/msks.yaml`) or its environment, with two keys:

```yaml
identity_file: ~/.ssh/id_ed25519 # the private half
pubkey_file: ~/.ssh/id_ed25519.pub # the public half
```

When your key sits in your ssh agent, `pubkey_file` alone serves `msks
create` and every ssh session: the agent signs, and msks reads no private
half. The secrets unlock is the exception. It opens the private half from
the file `identity_file` points at. Set both files on a client that
unlocks secrets.

### `identity_file`: the private half

`identity_file` names your private key file, read in place. msks derives the
public half from it at create, and the key file is never copied into msks's
state

But session resolution consults your own ssh-agent first. When `SSH_AUTH_SOCK`
names a live agent holding that key, every session signs through the agent and
the file's encryption stops mattering. The match is on key material, so the
file it came from and its name do not matter (`ssh-add` it). Sessions then
work from `pubkey_file` alone, and the private half need not be on disk. The
secrets unlock still reads the private half from the file `identity_file`
points at. The passphrase paragraph below covers what happens when that file
is encrypted.

If your ssh key is not already in an agent, a key no agent holds is staged
in memory as an unencrypted OpenSSH-format key (`ed25519`, `ecdsa`
P-256/P-384/P-521, or `rsa`). msks never types a passphrase.

A passphrase-encrypted `identity_file` raises the session's one passphrase
prompt when the daemon's locked secret rows need it. The TUI asks once per
session, when the tree opens. The GUI asks once per window session: the window
offers the unlock when it opens and after each connection pick, and one ask
serves the session. The answer unlocks every locked secret row for the
session. Escape or Cancel leaves the secrets locked. They stay named as
`locked`, on the TUI's secrets page and the GUI's Secrets tab, and the `u`
action or the Unlock button asks again.

### `pubkey_file`: the public half

`pubkey_file` names a `.pub` file, and a create with it set plants that one
line as the workspace's identity and reads no private material at all. This is
the form for a key you keep encrypted on disk: the public half sits in the
`.pub` file, and ssh sessions sign through your agent when it holds the
key. The secrets unlock still needs `identity_file` on the client that
runs it.

`msks console` will work to access a workspace if you've lost your key.

When the key changes later (a rotation, a lost key, a new client
machine), [your ssh key](ssh-key.md) walks through the change. It
covers the config edit, the workspaces created with the old key, and
the secrets.

### Where the private half lives at runtime

An agent-held key stays in the agent: msks asks it to sign, and the file on
disk is never opened. A key msks stages itself runs in a transient in-process
agent that dies with the session. And a session you forward your agent into
(`ssh_options` with `-A`) carries the agent you named into the workspace. The
workspace identity msks mints stays separate, and your keys arrive only where
you forwarded them.

With neither key naming a usable source, `msks create` refuses with a line
saying so. It is the one command that needs the identity at its start.

## Importing a guest VM image

On first run, a workspace image has not been imported, so you are not able to
create guest VMs. A workspace image arrives either from the published channel
(`msks image import` in [the TUI](tui.md), or the [images](images.md) chapter's
URL form) or from a local build.

These images are hosted on github, and the TUI enumerates them for you and
allows you to import one. There are currently Debian, Fedora and NixOS guest
images corresponding with the most recent msks release.

![The first run's image page: the catalog empty, the published channel enumerated; the import modal holds the terminal while the daemon downloads](screens/first-run-import.svg)
