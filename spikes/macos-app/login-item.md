# The login item spike (#1459)

Phase 2 of #1448 (umbrella #1446): the decision record for the
LaunchAgent's program. The phase's callable and the plist write
landed with #1455's extraction; this spike decides what the
plist runs when the app is behind the flow, and the mechanics
below were verified live on macOS 27.2.1 (arm64) with a
throwaway script .app, a real `~/Library/LaunchAgents` plist,
and real `launchctl bootstrap`/`kickstart`.

## The pick: `open`, never a recorded path (option a)

The issue named two options for the app-moved problem:

- **(a)** the plist launches `/usr/bin/open -a msks --args
--start-vm`, so LaunchServices resolves the app wherever it
  lives, and the app's `--start-vm` arm runs the bundled
  `limactl start` headless and exits;
- **(b)** the app rewrites the plist on each launch when its
  own path differs from the recorded one.

**(a) is the pick.** It records no path anywhere, so there is
nothing for a move to strand. It also survives the Gatekeeper
translocation of a first launch, where (b) has a first-order
bug: a rewrite "on each launch" records the translocated path
on the first launch (the randomized read-only mount
`…/AppTranslocation/<uuid>/d/`), and the login boot then runs
a dead path until the app is launched once more from its real
home. The issue's acceptance criterion — the translocated path
appears in nothing the app persists — is free by construction
under (a) and a state machine under (b).

The shipped form differs from the issue's sketch in one word:
`-b <bundle identifier>` instead of `-a msks`. The identifier
(`sh.msks.client`, read from the bundle's own `Info.plist` at
plist-write time, never a second copy of the build's constant)
survives a rename of the `.app` bundle, where a name lookup
(`-a msks`) does not, and no other app can collide with it.

## The live probes (macOS 27.2.1)

All of these ran for real on this host; the acceptance harness
(`test_hostsetup_macos_acceptance.py`) re-pins the launchd
rounds on a disposable runner.

1. **`open --args` delivers argv to a fresh launch.**
   `open -b <id> --args --start-vm` reached the app's main()
   with `argv=[--start-vm]`. A launch by path delivers the same
   way; a bundle the database has not seen resolves after
   `lsregister -f` (a first path launch registers it too).
2. **Without `-n`, the args never reach a running app.** With
   one instance alive, plain `open -b <id> --args X` merely
   activated it: one PID, no new argv. The plist therefore
   carries `-n` — a login boot always finds the app not
   running, but the install-time kickstart runs while the
   onboarding window is, and it must prove the real path.
3. **`-n` while running works.** A second instance launched,
   received `--start-vm`, and exited. The arm never imports Qt,
   so no window, no Dock disturbance; `-g` keeps the launch in
   the background besides.
4. **LaunchServices follows moves and renames.** After `mv` of
   the registered app to another folder and a rename of the
   bundle, `open -b <id>` resolved the new path (verified for
   both a Finder-style drag semantics and a shell `mv` — the
   live tracker follows the file, and the database persists
   across reboots). A Finder drag was the issue's acceptance
   case; the shell move is the harder one and it held too.
5. **`open` works from a launchd job.** A real
   `~/Library/LaunchAgents` plist whose program was the open
   shape, bootstrapped and kickstarted through `launchctl`,
   launched the app with the argument — launchd's stripped
   environment is enough (`open` needs nothing but the
   LaunchServices session a gui-domain agent runs in).
6. **The failure shape is readable, not silent.** With the app
   deleted, the kickstart left `open` exiting 1 with
   `LSCopyApplicationURLsForBundleIdentifier() failed…` on the
   job's stderr — which the plist's `StandardErrorPath` lands
   in the login log. The "silent login failure" the issue
   feared is the one case the log cannot miss.
7. **`limactl start <missing>` creates a default-template VM**
   (the deprecated create-if-missing form, a multi-gigabyte
   download). Pre-existing behavior of the CLI's plist shape;
   the app's uninstall removes the agent with the VM so the
   state does not arise. It shaped the smokes: the build and
   zip-roundtrip checks run the arm under a read-only
   `LIMA_HOME`, where limactl refuses fast and the arm's login
   log record is the deterministic proof the chain ran.

## The translocation record

Apple's App Translocation (Gatekeeper Path Randomisation): a
quarantined app opened through LaunchServices may run from a
randomized read-only mount under
`/private/var/folders/…/T/AppTranslocation/<uuid>/d/`. The
exact trigger is undocumented and has changed over macOS
releases; testing on Ventura (Eclectic Light, 2023-05) found
translocation even after a Finder move to `/Applications` and
after the quarantine flag cleared, so the pre-14.1 "moved once,
never again" rule cannot be relied on. macOS 14.1 changed the
trigger again (the issue's note); the verified behavior above
is from macOS 27.2.1.

Consequences, taken as design rules rather than triggers:

- **Nothing the app persists may hold a bundle path** — the
  login plist (open, no path), the shims (the row stands down
  while the bundle runs from a path carrying `AppTranslocation`,
  its note naming the move-and-rerun remedy), the onboarding
  state (no paths), the client config (no paths).
- **The login boot does not care where the app lives.** Even a
  still-translocated resolution works: LaunchServices resolves
  the app (translocated copy included), the copy carries the
  whole bundle, and the arm's `limactl start` acts on
  `~/.lima`, which is user ground untouched by translocation.

The reboot-shaped acceptance (open the freshly-downloaded app
the Gatekeeper way, onboard, move to `/Applications`, reboot,
the VM comes back) is the human run the harness cannot make:
it needs the Gatekeeper wall's click and a real reboot. The
automatable rounds — the open program through real launchd,
the move-follow, the bootout — ride the acceptance module.

## Where the pieces live

- `msks.client.hostsetup_macos.agent` — the phase:
  `login_program` (open shape with a bundle, limactl shape
  without), `open_program` (the argv, identifier read from the
  Info.plist in hand), `agent_plist` over the caller's program.
- `msks.client.hostsetup_macos.startvm` — the `--start-vm`
  arm: resolves the bundle at run time, runs the bundled
  `limactl start`, appends the run's record to the login log,
  exits with the command's code. No Qt import, no paths in the
  record.
- `scripts/app/launcher.c` — the GUI stub maps a first
  argument of `--start-vm` to
  `python -m msks.client.hostsetup_macos.startvm`.
- `msks.client.hostsetup_macos.shims` — the translocation
  stand-down (`TRANSLOCATION_MARK` in the contents path).
- `scripts/build-app.sh` and `scripts/smoke-app.sh` — the arm
  check under a read-only `LIMA_HOME`.
