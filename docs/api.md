# The HTTP API

Everything the client does goes through one versioned HTTP surface:
`/api/v1`, HTTPS with a bearer token over TCP, or a unix socket with
peer-credential authentication for same-host clients. The CLI and TUI
chapters describe the commands that wrap these endpoints. This chapter is
the surface itself, for scripts and integrations that speak to msksd
directly.

The machine-readable schema ships with the daemon: `GET
/openapi.json` answers an OpenAPI 3.1 document covering every
REST route below, served unauthenticated alongside the
interactive `/docs`. The schema covers routes, never data. The
prose here owns the behavior; the schema owns the shapes.

## Authentication

There are two listeners for the API.

**The TCP listener** serves HTTPS and WSS on the `host`/`port` settings
(`MSKSD_HOST`/`MSKSD_PORT`, default `127.0.0.1:8660`). Every request carries
a bearer token in the `Authorization` header. TLS is verified against the CA
the daemon mints at first serve (`msks-ca.pem` in the state dir), the same
CA that signs the daemon's serving certificate. The first token is seeded by
the `bootstrap_token` setting at first boot. The [Configuration
chapter](config.md) carries the setting and its environment variable. After
that, a token holder mints tokens through the API itself (below). The dev
daemon seeds its own first token from a file the dev script writes: a
dev-workflow artifact, not a deployment's path.

**The unix socket** binds at `MSKSD_SOCKET` (default
`$XDG_RUNTIME_DIR/msks/msksd.sock`) and authenticates by peer credentials:
the daemon's own uid passes, and so does any member of the socket file's
group. The file is mode 0660; `chgrp` it to a shared group to admit that
group's members without a token or TLS. Membership resolves the way login
resolves it: every supplementary group the account database holds for the
user counts, including the nesting a directory backend (SSSD with AD)
expands itself. The daemon keeps no membership cache of its own. Removing a
member takes effect at the next request, once the account database serves
the change. A daemon without a runtime dir (a container, a hand-written
unit) serves TCP alone until the setting gives a path. The socket is the
same-host path (a local script, or the client's default candidate path). The
TCP listener is the remote path. Neither weakens the other: TCP without a
token answers 401.

A missing, expired, or revoked token answers 401. The console, forward, and
events websockets take the same bearer token in the handshake's
`Authorization` header, never a URL parameter. The credential therefore
cannot appear in a proxy's access log. A failed handshake closes **4401**;
4404 is an unknown workspace on the console and forward, and 4405 is a
workspace name two or more owners hold (the reason names the owners and
the by-id remedy).

## Enabling the TCP interface

The TCP listener serves loopback from the first start: the dev
daemon and the NixOS module both do. Reaching it from another
machine is three settings and one file:

1. **Bind beyond loopback.** Set `host` to the address the
   remote client reaches: a specific interface's address, or
   `0.0.0.0` for every interface. The setting is read at
   startup; a reload applies it at restart.
2. **Ship the CA to the client.** Copy `msks-ca.pem` from the daemon's state
   dir to the client machine and point the client at it (`MSKSC_CAFILE` for
   the msks client, `--cacert` for curl). The daemon's certificate is signed
   by this CA alone. The system roots know nothing about it.
3. **Ship a token.** Mint one through the API itself (`POST
/api/v1/tokens`; the first one comes from the `bootstrap_token`
   setting above). Hand it to the client: `MSKSC_TOKEN` for the msks
   client, or the `Authorization: Bearer` header for anything else.

Then the first call, from the client machine:

```bash
export MSKSC_URL=https://msksd.internal:8660
export MSKSC_TOKEN=mskstok_...
export MSKSC_CAFILE=/etc/msks/msks-ca.pem
curl --cacert "$MSKSC_CAFILE" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  "$MSKSC_URL/api/v1/health"
{"status": "ok", "version": "0.3.0", ...}
```

A deployment that wants the listener reachable only from the
same host keeps the loopback bind and uses the socket beside
it. The [Configuration chapter](config.md#the-api-listener)
carries both settings and the socket's tradeoffs.

## Health and defaults

- `GET /api/v1/health`: the daemon's version, its host's
  machine name (the architecture its workspaces boot; the
  [TUI's published image list](tui.md) filters on it), and the
  image it itself booted from (the `msksd.image=` command-line
  fact, for drift checking). It is unauthenticated by design:
  the route a load balancer can probe without a token.
- `GET /api/v1/create-defaults`: the sizes a create uses when
  the request gives none (`root_mib`, `home_mib`).
- `GET /api/v1/probe`: the secrets-interception probe row: the
  seeded placeholder's id, sentinel, host and port, username,
  and the fixed credential. The [secrets
  chapter](secrets.md#the-probe-endpoint) owns the
  verification flow.

## Workspaces

The row's lifecycle is four verbs and a queue of actions:

```bash
# create: the name is the everyday reference; egress arms the
# network posture; image resolves against the catalog
curl -X POST "$MSKSC_URL/api/v1/workspaces" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name": "ws1", "egress": true}'
```

### Ownership and addressing

Every row carries `owner_uid`, the uid of the peer credential that
created it. The caller's uid is the owner filter on every read: a
non-root caller sees and addresses its own rows alone, and a row
another owner holds answers 404 exactly like an absent one. No verb
leaks existence. Root and the daemon's own uid (the uid the TCP
surface maps every caller onto) see every row.

Workspace names are unique per owner, so two owners may each hold a
`build`. A bypass caller (root, or the daemon's own uid) addressing a
bare name two or more owners hold gets the ambiguity error, its own
shape and never the not-found path:

```json
{
  "detail": {
    "error": "ambiguous_workspace",
    "name": "build",
    "owners": [
      { "uid": 4242, "name": "alice" },
      { "uid": 4243, "name": "bob" }
    ]
  }
}
```

The `owners` frames carry the account name when the host holds one
and `null` for a uid no account holds. The remedy is either the
workspace's id or the owner scope below.

The owner scope is the `owner` query parameter (`?owner=alice`) on
the workspace-ref routes: `GET …/workspaces/{ref}`, `start`,
`stop`, `reset`, `resize`, `mounts`, `ssh-key`, `clone`, `DELETE`,
and the 405 `PUT`/`PATCH` refusal. The value is an account name
the daemon resolves to a uid, and the request's ref resolution
runs against that owner's rows alone. The scope changes the view
alone: the request still acts with the caller's own authority. A
clone through a scope creates the new row as the caller's. The
scope always filters, even when the named owner is one the owner
filter would bypass (root's own rows, the daemon account's): an
explicit scope resolves as that one owner alone, which is the one
path a plural name takes to them. A decimal-uid spelling reaches
a dead owner the same way. The scope is a bypass caller's tool:
any other caller passing it gets 403 with the named cause, and a
name no account holds answers 404.

- `GET /api/v1/workspaces`: every row, with its image paths,
  status, and recorded facts. `GET …/workspaces/{id}` is one
  row; the id also accepts the name.
- `POST` creates (the [create defaults](#health-and-defaults)
  fill unnamed sizes); `DELETE` removes the row and its
  volumes. `PATCH`/`PUT` answer 405: a workspace is immutable
  after create, the name moves through `…/rename` and sizes and
  topology through `…/resize`. A create whose name another row
  already holds answers 409 `workspace exists`; the existing
  row keeps its id, and the create must be retried with a new
  name.
- `POST …/start` and `…/stop` drive the VM. `…/reset` wipes
  the root overlay to its first-boot state. `…/resize` grows
  the root overlay, grows or shrinks the home volume, and
  moves the cpu and memory sizes. `…/ssh-key` reads the
  workspace's planted public identity.
  `…/secret-coverage` flips the owner-wide placeholder
  posture. `POST …/mounts` sets the workspace's [share
  mounts](mounts.md), the full replacement list, applied at
  the next start:

```bash
curl -X POST "$MSKSC_URL/api/v1/workspaces/ws1/mounts" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"mounts": [{"host": "/srv/projects", "guest": "/mnt/projects"}]}'
```

The daemon validates the list against its #667 gates (a host path outside
the allowed roots, and one that does not resolve under them, are named
400s). It answers with the refreshed row. Every row the daemon serves
carries `mounts`, the derived `mount_issues`, and `mounts_pending`. The
`mount_issues` field holds the skip state that `msks ls` and the TUI render.
The `mounts_pending` field says whether the configured set differs from the
set the last start attached, and the next-start notes key on it. The row
carries `sizes_pending` the same way: whether the row's deferred sizes (root
growth and the vcpu/memory topology) differ from the ones the last start
booted — True until a start takes them. A workspace no start has booted reads
True, so a row from a database that predates the field reads True until its
next start. `msks
mount`/`umount` and the TUI's editor use this route.

- `GET`/`PUT …/home`: export and import the home volume as a
  byte stream, the same stream `msks home import`/`export`
  use.
- `GET`/`PUT …/root`: export and import the root overlay as a
  byte stream, the same stream `msks workspace export`/`import`
  use ([the transfer chapter](transfer.md) holds the semantics).
  A `PUT` lands the uploaded qcow2 atomically with its backing
  reference rebased onto the base image the row resolves, and
  answers `{"id": "…", "bytes": …}`. Each completed move is
  announced as `root.exported` / `root.imported` with the byte
  count.
- `POST …/clone`: copy one stopped workspace into a new one
  (the [cloning chapter](cloning.md) holds the semantics — both
  disks, the create-time config, verdicts and scoped
  placeholders left behind). The body is `{"name": "…"}`
  with one option, `copy_allowlist` (true carries the source's
  egress allowlist; the default leaves it with the source), and
  the reply is the new workspace's row:

```bash
curl -X POST "$MSKSC_URL/api/v1/workspaces/ws1/clone" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name": "fork"}'
```

A running source answers 409, a taken name answers 409, and a
state disk under its floor answers 507.

- `POST …/rename` rewrites one workspace's label. The body is
  `{"name": "…"}` and the reply is the workspace's own row,
  the label moved and everything else as it was:

```bash
curl -X POST "$MSKSC_URL/api/v1/workspaces/ws1/rename" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name": "task-42"}'
```

The name is row state alone: the immutable id, the disks, the
ssh identity, the mounts, and the egress posture stay exactly
as they are. No byte moves, and a running workspace renames the
same as a stopped one. The guest's hostname keeps its creation
name: the seed baked it at create, and a rename never re-bakes
it. A later seed renewal (a changed mount set, a rotated
interception CA) bakes the row's current name, and the
re-provisioned guest takes it. The old name stops resolving the
moment the rename lands.
The new one resolves to the same row. The new name follows the
create grammar (the create route's own charset and length
bound). A name any workspace's id or the row's owner view
already holds answers the 409 `workspace exists` the create
answers. The row keeps its label. A rename to the name the row
already answers is a no-op: the row stands and nothing is
published. The rename serves the `owner` scope like every
workspace-ref route.

The behaviors each verb drives are the CLI chapter's subjects:
[create](cli.md#msks-create) and its fields, [resize](cli.md#msks-resize),
and the home stream through [msks home](cli.md#msks-home). The reset surface
is API-direct.

## Images

The catalog the workspaces boot from:

- `GET /api/v1/images`: every row (name, version, hash, the
  default designation, kernel facts, description, import
  time).
- `POST /api/v1/images`: import. A URL (the published
  channel's rows are URLs) or a local path the daemon reads.
  The compressed form (`tar.zst`) is accepted directly and
  hashes to the shipped bytes.
- `POST/DELETE …/images/default`: designate or clear the
  default image a create uses when its request gives none.
- `PATCH …/images/{digest}`: rename a row; `DELETE` removes
  one (refused while a workspace still boots it).

The import, in the form the channel's rows give:

```bash
curl -X POST "$MSKSC_URL/api/v1/images" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"source": "https://…/debian.tar.zst"}'
```

The [images chapter](images.md) owns the archive layout, the
manifest, and the published channel.

## Secrets

The placeholder store, per the [secrets chapter](secrets.md):

```bash
# mint: owner-wide with no workspaces target, the destinations
# the swap binds, the value itself
curl -X POST "$MSKSC_URL/api/v1/secrets" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name": "github_api", "dests": ["api.github.com"],
       "value": "ghp_..."}'
```

The mint answer carries the **sentinel**, never the value. `GET
/api/v1/secrets` lists rows with coverage and expiry; `GET …/secrets/{id}`
reads one row's sentinel back; `POST …/renew` extends a lifetime; `DELETE`
revokes. The audit trail is `GET /api/v1/secrets/audit`. A locked store
answers `GET /api/v1/secrets/pending` and takes `POST
/api/v1/secrets/unlock`: the operator's passphrase window the secrets
chapter describes.

## Tokens

`GET`/`POST /api/v1/tokens` and `DELETE
/api/v1/tokens/{token_id}`: a token holder mints, lists, and
revokes bearer tokens. The token surface is API-direct (the
client ships no token command). A revoked token's next request
answers 401.

```bash
curl -X POST "$MSKSC_URL/api/v1/tokens" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name": "ci"}'
```

## Storage

`GET /api/v1/storage`: the state disk's capacity report (the
volumes' sizes, the images' weight, the headroom). The
[storage chapter](storage.md) owns the accounting.

```bash
curl --cacert "$MSKSC_CAFILE" \
  -H "Authorization: Bearer $MSKSC_TOKEN" \
  "$MSKSC_URL/api/v1/storage"
```

## Egress consent

The consent surface the decider drives, per the [egress
consent chapter](egress-consent.md):

- `GET …/workspaces/{id}/egress`: the rules view: mode,
  allowlist, the in-effect verdicts.
- `PUT …/egress/policy`: the posture switch
  (`{"mode": "static", "allow_list": [".deb.debian.org"]}`),
  the endpoint behind `msks egress mode`.
- `GET …/egress/requests`: the held requests and their trail;
  `POST …/egress/requests/{rid}` records a verdict (allow/deny,
  with a duration); `DELETE` revokes an in-effect one.

## The websockets

Three streams use the same listener and the same token:

- `wss://…/api/v1/events`: the event hub. It carries workspace
  status frames, the egress consent frames (`egress.rules`,
  `egress.request`, `egress.resolved`), and the secret
  lifecycle events. Every frame that names a workspace reaches
  that workspace's owner alone, beside root and the daemon's own
  uid. Frames the daemon serves daemon-wide — the image
  catalog's `image.changed` and the `storage.pressure`
  transitions — reach every socket. A client that announces
  itself as a decider receives that workspace's pending holds;
  `msks egress watch` prints the frames as lines. Every publish
  also writes one INFO
  line to the daemon's journal (#762), so the event history
  stays readable after the subscribers are gone. The lines carry
  the frames' identifiers, names, hosts, ports, paths, and
  counts; secret values and sentinels never appear in them.
- `wss://…/api/v1/workspaces/{id}/console`: the guest's serial console as a
  bidirectional byte stream. Ctrl-] detaches in the client. The [console
  chapter](cli.md#msks-console) covers the interactive form.
- `wss://…/api/v1/workspaces/{id}/forward/{port}`: raw TCP
  bytes between the client and that port on the workspace's
  tap, the pipe `msks forward` and ssh's ProxyCommand use. A
  workspace without egress is refused with close code 4501
  before any connection.
