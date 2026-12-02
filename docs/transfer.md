# Moving a workspace between installs

A workspace whose state lives in its root overlay (apt-installed
packages, `/etc` changes) moves between two msks installs as one
file. `msks workspace export` writes a stopped workspace to a
bundle: both disks and the create-time config. `msks workspace
import` creates a workspace on the target daemon from that file.

```bash
# on the source install
msks workspace export my-workspace -o my-workspace.tar

# move the file (scp, rsync, a shared disk), then on the target:
msks workspace import my-workspace.tar
msks start my-workspace
```

`--name` gives the imported workspace a new label. `--copy-allowlist`
carries the bundle's egress allowlist into the workspace, the flag
`msks clone` takes.

## The bundle file

The bundle is an uncompressed tar with three members:
`manifest.json`, `root.qcow2`, and `home.ext4`. The manifest holds
the workspace's create-time config beside each member's sha256. The
import verifies both digests before it uploads anything, and a
bundle that fails the check is one line and nothing installed. The
members carry no owner and no timestamps, and the same workspace
state exports the same bytes twice.

The export holds the bundle plus the two disk streams beside it
while it writes the tar. The import holds the bundle plus the two
extracted members while it uploads them. Both pairs live on the
bundle's own filesystem, and the export and import sweep them
afterwards. Free space for roughly twice the workspace's disk
bytes at each end.

## What copies and what starts fresh

The pair applies the clone route's doctrine across daemons
([the cloning chapter](cloning.md) holds the full semantics):

- **Both disks copy.** The root overlay and the `/home` volume
  arrive byte for byte: installed packages, `/etc` changes,
  everything under `/home`.
- **The create-time config copies.** The sizes, the CPU and memory
  topology, the egress mode, the mounts, the login user, and the
  `user_data` payload all ride the manifest.
- **The ssh identity copies.** The manifest carries the public
  line, and the imported workspace signs with the same operator
  key. The private key never leaves the operator's client.
- **The id, the egress address slice, the in-effect consent
  verdicts, and per-workspace secret placeholders start fresh.**
  The daemon mints the id; the workspace re-earns each `allow
forever`; a placeholder minted against the source's id does not
  swap on the new tap.
- **The static allowlist starts empty** unless the import takes
  `--copy-allowlist`. A workspace under `interactive` mode earns
  its allows anew. A workspace under `static` mode answers every
  name NXDOMAIN until the operator sets its list.

The timezone the manifest carries does not ride the create: the
importing host pins the row's timezone, the way every create does.

## The image the overlay binds to

The root overlay is a qcow2 copy-on-write file over a catalog
image. The import resolves that image on the target by its digest,
and an install whose catalog lacks the digest refuses before any
disk lands:

```text
msks: 404: no such image: 6a1f…
msks: import the image first (msks image import), then run the workspace import again
```

Import the image first, then retry:

```bash
msks image import https://images.example.com/workspace-mine-1.0.tar
msks workspace import my-workspace.tar
```

A catalog image with the same digest is byte-identical to the
source's, and that is what makes the copy sound: the import
rebases the overlay's backing reference onto the target's copy of
the image, and the guest reads the same blocks either way. A
workspace created with explicit kernel/rootfs paths instead of a
catalog reference carries those paths in the manifest. That import
works when the paths exist on the target host, and the daemon
refuses when they do not.

## The stopped-source rule and the first boot

The source must be stopped to export, the same rule the home
volume moves and the clone route keep. A running workspace answers
`409` with the instruction to stop it first.

The imported workspace mints a fresh id, and the seed's
`instance-id` is the id. Cloud-init keys its run-once semantics
off the instance id, and the target's first boot re-runs the seed
blocks: the target daemon's interception CA is staged over the
source's, and the mounts block re-runs. The `user_data` payload
re-executes too. Anything non-idempotent in the payload runs a
second time.

The create lands before the disk uploads, and an upload that
fails takes the created workspace with it: the command removes
the row it just made, a removal that fails says so and names the
`msks rm` that finishes it, and the retry starts clean.

Mounts ride the manifest and the create validates them against
the target's own host paths. A host path the target cannot mount
refuses the import with the gate's own refusal, and nothing
lands: the create answers a `400` that names the path and its
gate. After the import, the listing's unresolved-mount marker
covers drift the way it does on any workspace
([the mounts chapter](mounts.md) covers the gates and the skips).
`msks mount` and `msks umount` edit the set from the target side.

## The identity gotchas

The pair carries the cloning chapter's gotchas. The imported
workspace holds the same `machine-id`, the same ssh host keys, and
the same application secrets the source's first boot minted. Both
installs now trust one guest identity: a `known_hosts` entry, a
deploy key. Rotate what matters before the two workspaces run
side by side, or keep only one of them.

The manifest is the bundle author's word: the mounts, the
`user_data`, and the image choice it carries become the
workspace's create-time config. The digests cover the two disks
against corruption; they do not vouch for the author. Import
bundles you exported yourself, or bundles from an operator you
would hand a create to.

## The lighter recipe

A workspace whose state is all under `/home` moves with the home
pair alone: `msks image import` the image, `msks create` with the
same config, `msks home import` the volume
([the storage chapter](storage.md) covers the home streams). The
workspace bundle is for the root overlay: the packages and
configuration that live outside `/home`.

## The endpoints

The root overlay travels through the daemon's authenticated
listener as byte streams, the home pair's own shape:

```text
GET /api/v1/workspaces/{id}/root    → the overlay file's bytes, streamed
PUT /api/v1/workspaces/{id}/root    → replaces the overlay from the body
```

The import's create goes through the create route with the image
pinned by its digest. Each completed move is announced on the
events channel as `root.exported` / `root.imported`, with the byte
count. The upload lands atomically: a refused or cut-off body
leaves the existing overlay in place, and the state-disk floor
answers `507` before the body starts.
