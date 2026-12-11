"""The daemon's shared leaf vocabulary (#387).

Every module here is stdlib-only and owns a piece of the language
the daemon's layers speak to each other:

- ``vm`` — the backend-neutral workspace spec and status types
- ``failures`` — the workspace failure class the driver boundary
  and the data plane raise (#401; its own leaf since #416, so an
  error-only importer pulls no VM vocabulary)
- ``egress`` — the allowlist grammar plus the consent lifecycle
  vocabulary (decisions, durations, the decider-facing row shape)
  and the decided side #401 added: verdict TTL resolution and the
  pin shape consent hands the data plane
- ``images`` — the image-reference grammar (hash shape, version
  ordering) the catalog and the client share (#397)
- ``owners`` — the workspace-addressing vocabulary two owners
  make (#1084): the ambiguity error's kind word and the websocket
  close code its dials take
- ``tokens`` — the bearer-token grammar every minting and parsing
  site validates against
- ``sockets`` — the local-listener socket paths (#555): the
  default place the daemon binds its unix listener and the
  client's dial looks for it, so an unconfigured same-host pair
  finds each other
- ``time`` — deadline predicates over naive-UTC stored deadlines
- ``version`` — the daemon's version string, its single home
  since #407 moved it off the package root
- ``hosts`` — the host-setup vocabulary (#1457): the daemon's
  config-file path, the CA's file name in the state dir, the uv
  pin, and the dev-build refusal — what the setup tools (the
  client's macOS phases and the server's Linux tools) and the
  daemon agree on, so the written and fetched paths cannot drift
  from the read ones

Layers above import from here; modules here import nothing from the
daemon. ``src/msks/tests/test_layering.py`` holds the layering to
that rule and the edge whitelist that documents it.
"""
