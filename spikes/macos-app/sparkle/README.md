# sparkle (the in-place updater spike, #1462)

Phase 3 of #1446 (phase umbrella #1449): the spike that
measures whether Sparkle 2 can update an ad-hoc-signed
`msks.app` in place — the question #1462 records on the phase
umbrella before deciding between an in-place updater and the
open-the-download route (which shipped as this issue's
baseline).

## The verdict: yes, it works — the wiring is the cost

Sparkle 2.10.1 updated an ad-hoc-signed app in place, on this
host (macOS 26, Xcode 27 — well past the issue's macOS 15
measure). The whole round landed in the spike's log:

```text
launch 1.0
updater started
check sent
user-initiated check started
update found: 1.1 — auto-reply install
download finished, extraction started
ready to install and relaunch — auto-reply install
installing (application terminated: 0)
launch 1.1
updater started
permission asked — automatic checks yes
check sent
user-initiated check started
no update found: You’re up to date!
installation dismissed
```

That is: v1.0 launched from a user-writable path, found the
update in the appcast, downloaded the zip and validated its
**EdDSA signature** (a bad signature aborts the round at the
extraction step), terminated the app, replaced the bundle in
place, and relaunched it at the new version — which then found
nothing to update. After the round, the bundle at the install
path reads `1.1` in its `Info.plist` and
`codesign --verify --deep --strict` passes on it, still
`flags=0x2(adhoc)`.

The "sheet" was a custom `SPUUserDriver` whose
`showUpdateFoundWithAppcastItem:state:reply:` answers
`SPUUserUpdateChoiceInstall` programmatically — the standard
sheet is the same flow with a human's click in that one slot,
which a GUI run could not drive headless.

## The mechanics the round pinned

- **Sparkle itself ships ad-hoc signed.** The 2.10.1 release's
  framework and its nested `Updater.app` both carry
  `flags=0x10002(adhoc,runtime)`. An ad-hoc host signs the same
  way a Developer ID host re-signs: inside-out, the XPC
  services and `Updater.app` first, the framework, then the
  app. `build.sh` records the order.
- **EdDSA carries the update's authenticity, independent of
  Apple signing** — the property the umbrella's decision list
  predicted. The app's `Info.plist` carries `SUPublicEDKey`;
  `bin/sign_update` signs each release zip with the private
  key; a mismatched signature ends the round.
- **A user-writable install is the write path.** A drag install
  to `/Applications` is user-owned, so the swap needs no
  privilege. An admin-owned location would prompt.
- **No Gatekeeper wall on the update.** Sparkle downloads the
  zip itself, and its downloads carry no quarantine attribute
  (Sparkle strips it by design), so an in-place update never
  sees the wall the first install's Open-once passes. The
  Open-once step is a cost of the download route alone.
- **The rpath is part of the embedding.** The app binary needs
  `@loader_path/../Frameworks` or dyld refuses the framework at
  launch (`no LC_RPATH's found`).

## What wiring it into msks would take

The round works, but msks's bundle is hand-rolled — a Python
client with a compiled C launcher, no Xcode project — and
Sparkle is an Objective-C framework. The wiring, per the
follow-up issue this record opened:

1. Vendoring the pinned Sparkle release into the repo (or
   fetching it in `build-app.sh` against a recorded checksum),
   embedding it under `Contents/Frameworks`, and adding the
   inside-out ad-hoc signing pass plus the binary's rpath.
2. Driving the updater from Python: `pyobjc-framework-Cocoa`
   plus a hand-written bridge to `SPUUpdater` (no maintained
   PyPI binding for Sparkle 2 exists), or a tiny compiled
   helper beside `launcher.c`. The bridge owns
   `SUFeedURL`/`SUPublicEDKey` in the bundle's `Info.plist`
   and the menu item or Settings button that calls
   `checkForUpdates`.
3. The release workflow gains the appcast: `generate_appcast`
   or `sign_update` over the `.app.zip` it already publishes,
   the private key as a CI secret, the appcast beside the zip
   in the release.
4. The GUI's own check (#1462's banner and Settings row)
   already names the release; the wiring routes its Download
   action into Sparkle's flow instead of the fetch-and-reveal.

Against that: the app updates only at release cadence, the
drag route costs one Gatekeeper wall per version, and the
download route has now shipped. The follow-up issue exists so
the decision is revisitable; the spike's answer stands behind
it.

## Layout

- `main.m` — the spike's app: the custom `SPUUserDriver` that
  auto-answers the sheet's asks, the launch-log that proves
  the relaunch, and the check a user's menu item would fire.
- `build.sh` — the two versions, the inside-out ad-hoc
  signing, the EdDSA-signed update zip, and the appcast, with
  the run's commands at the top.

The run's working directory was `/tmp/sparkle-spike` (the
extracted Sparkle 2.10.1 release, the compiled binary, the
generated EdDSA pair, the served appcast, and `launched.log`).
