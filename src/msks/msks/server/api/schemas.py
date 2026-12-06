"""The /api/v1 request models and their validation grammar."""

import re

from pydantic import BaseModel, ConfigDict, Field

from ...identity import LOGIN_NAME_RE

#: The home volume's create and resize floor (#1428, #1429), in
#: MiB — the import path holds the same line against a body that
#: would land below it. Two skeleton copies (the placeholder msks
#: user's and the login user's) carry ~1 GiB of per-user
#: toolchain, so a smaller home fills at the first boot's
#: ``useradd -m`` and the workspace cannot be reached.
HOME_MIB_FLOOR = 2048


class TokenCreate(BaseModel):
    name: str = "api"


class SecretMint(BaseModel):
    """A mint request (#198, #339, #423): one placeholder row.

    Coverage (#339, #1083): an empty or absent ``workspaces``
    mints the **owner-wide** placeholder — one row, one sentinel,
    valid on every accepting workspace the minting owner holds; a
    non-empty list scopes the
    row to exactly those workspaces (each entry an id or name,
    #246). ``workspace_id`` is the pre-#339 single-workspace
    spelling and stays accepted; the two spellings cannot mix.
    The value is the operator's own secret (a file or stdin on the
    CLI, a masked field on the TUI); it is whitespace-stripped at
    both ends and never echoed in a response. Extra fields are
    refused by name: a pre-#423 client sending ``secret`` gets a
    422 naming the field instead of a mint that stores the wrong
    body.
    """

    # The stale-client catch (#423): pydantic's default silently
    # drops unknown fields, which would let a body misspelling
    # mint half of what the operator sent.
    model_config = ConfigDict(extra="forbid")

    workspaces: list[str] | None = Field(
        default=None, min_length=1, max_length=32
    )
    workspace_id: str | None = None
    name: str = Field(min_length=1, max_length=128)
    dests: list[str] = Field(min_length=1, max_length=32)
    # The same cap user_data carries: far more than any token or
    # key, small enough that a runaway upload fails validation.
    value: str = Field(min_length=1, max_length=65536)
    ttl_s: int | None = Field(default=None, ge=1)


class SecretCoverageSet(BaseModel):
    """A coverage flip (#339): ``all`` accepts owner-wide
    placeholders (#1083), ``scoped`` exempts the workspace from
    them."""

    secret_coverage: str


class SecretUnlockValue(BaseModel):
    """One row's unlocked plaintext (#514): the value the client
    decrypted from the row's ciphertext blob. Whitespace-stripped
    at both ends, the same strip the mint applies; never echoed."""

    model_config = ConfigDict(extra="forbid")

    placeholder_id: int
    value: str = Field(min_length=1, max_length=65536)


class SecretUnlock(BaseModel):
    """An unlock request (#514): one value per row, accepted only
    for rows whose ciphertext the pending list served under the
    live session window."""

    model_config = ConfigDict(extra="forbid")

    values: list[SecretUnlockValue] = Field(min_length=1, max_length=64)


class SecretRenew(BaseModel):
    """A renew request: the new lifetime in seconds from now."""

    ttl_s: int = Field(ge=1)


#: One destination allowlist entry: an exact hostname or a
#: label-anchored suffix (``.example.com`` matches every host under
#: example.com and never ``notexample.com``) — the forms the #194
#: spike's matcher binds.
DEST_PATTERN = re.compile(
    r"^\.?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$"
)
WORKSPACE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]*$"
#: The #41 payload cap, in characters (pydantic max_length): far more
#: script or cloud-config than any first boot needs, while keeping the
#: seed disk's staging small.
USER_DATA_MAX = 65536


class WorkspaceResize(BaseModel):
    """A resize request (#184, #277): the new disk sizes or
    topology, any side optional.

    The bounds match create — a resize is the create-time sizing
    revisited, so the same floors and ceilings hold.
    """

    root_mib: int | None = Field(default=None, ge=256, le=65536)
    # The create floor holds here too (the comment above): the
    # home must keep holding the skeleton the login user copied.
    home_mib: int | None = Field(default=None, ge=HOME_MIB_FLOOR, le=65536)
    cpus: int | None = Field(default=None, ge=1, le=64)
    mem_mib: int | None = Field(default=None, ge=64, le=1 << 15)


class ProxyCreate(BaseModel):
    """A proxy create request (#807, #808). The host fields are
    direction-shaped: a forward row names the daemon-side listen
    host (default loopback) and reaches the guest's
    ``target_port``; a remote row names the daemon-side target
    host (default loopback) and binds the workspace's own tap on
    ``listen_port``. The route refuses the fields the direction
    does not carry."""

    direction: str = Field(pattern="^(forward|remote)$")
    listen_port: int = Field(ge=1, le=65535)
    target_port: int = Field(ge=1, le=65535)
    listen_host: str | None = Field(default=None, max_length=255)
    target_host: str | None = Field(default=None, max_length=255)
    label: str | None = Field(default=None, max_length=200)


class EgressDecide(BaseModel):
    """A decider's verdict on a held request (#69)."""

    decision: str  # "allow" | "deny"
    duration: str = "tilrestart"  # once | 5m | 15m | tilrestart | forever


class EgressPolicySet(BaseModel):
    """A mode switch (#280): the new posture, and — when given —
    the allowlist that replaces the row's (a None keeps it)."""

    mode: str  # allow | static | interactive
    allow_list: list[str] | None = Field(default=None, max_length=256)
    # The empty-static confirmation: the switch runs past the
    # nothing-effectively-allowed refusal when the operator gave
    # it (the TUI's confirm dialog, the CLI's --offline).
    confirm_empty: bool = False


class ImageImport(BaseModel):
    """An import request: a host-side path to a container-image tar,
    or an ``https://`` URL the daemon downloads itself (#258).

    The daemon's filesystem must reach a path source (a store path
    via the share, or a state-dir path) — the API deliberately
    does not accept uploads yet. A URL source is fetched into the
    catalog's staging area under the import ceiling and deadline
    (``MSKSD_IMAGE_IMPORT_MAX_MIB`` / ``MSKSD_IMAGE_IMPORT_TIMEOUT_S``),
    verified against system TLS roots, and imported from the
    downloaded copy.

    An optional ``name``/``version`` override (#340) registers the
    archive under an operator-chosen pair — either key alone, the
    other from the archive's own manifest, whose pair stays
    recorded as the row's origin.
    """

    source: str
    name: str | None = None
    version: str | None = None


class ImageDefault(BaseModel):
    """A default-designation request (#270): the catalog reference
    whose image a bare workspace create boots.

    Every form the daemon resolves for a create's ``image`` field
    works here — hash, ``name:version``, bare name (newest),
    ``name@hash`` — and a miss is a named 404.
    """

    ref: str


class ImageRename(BaseModel):
    """A rename request (#340): the registered pair a cataloged
    image moves to.

    Either key alone keeps the other at its registered value; the
    composed pair must pass the override checks (non-empty, no
    ``:``/``@``) and must not collide with another row's
    ``name:version``. The archive's own pair stays recorded as the
    row's origin, and the hash — the row's identity — never moves.
    """

    name: str | None = None
    version: str | None = None


class WorkspaceCreate(BaseModel):
    # The workspace's name (#246): the operator-chosen label the CLI
    # addresses the workspace by — the same DNS-label charset the
    # id carried before the split (it still lands in display
    # surfaces, never in artifact paths). Optional: a nameless
    # workspace is addressable by its minted id only.
    name: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=WORKSPACE_ID_PATTERN
    )
    # The pre-#246 spelling of the same field: a client one version
    # behind keeps creating (the daemon treats its ``id`` as the
    # name and mints the id either way). Note the same client's
    # ``msks ssh`` on such a workspace must address it by the minted
    # id, and the old client looks it up under whatever reference it
    # typed.
    id: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=WORKSPACE_ID_PATTERN
    )
    # Either a catalog reference (image: "name:version", "name", or
    # hash — the default image when omitted) or explicit boot
    # artifacts (kernel/rootfs paths; the pre-catalog shape the
    # tests and dev flows still use).
    image: str | None = None
    kernel: str | None = None
    initrd: str | None = None
    rootfs: str | None = None
    cmdline: str | None = None
    cpus: int = Field(default=4, ge=1, le=64)
    mem_mib: int = Field(default=8192, ge=64, le=1 << 15)
    # Persistent-artifact sizes (#14), fixed at create; unset takes
    # the MSKSD_ROOT_MIB / MSKSD_HOME_MIB defaults.
    root_mib: int | None = Field(default=None, ge=256, le=65536)
    # 2048 MiB is the skeleton floor: a workspace home carries the
    # placeholder msks user's copy and the login user's copy of
    # /etc/skel, which since #1429 includes the per-user managed
    # pi install (~120 MiB each) and the per-user Claude Code
    # native install (~384 MiB each) — two copies run past
    # ~1 GiB, and a smaller home fills at first boot, the login
    # user's key write fails, and the workspace cannot be
    # reached.
    home_mib: int | None = Field(default=None, ge=HOME_MIB_FLOOR, le=65536)
    # Egress networking (#52): boots with a virtio-net NIC onto a
    # per-VM host tap — the default. "egress": false opts
    # into the no-NIC posture.
    egress: bool = True
    # The consent mode and static allowlist (#69), fixed at create.
    # ``egress_mode`` picks the enforcement posture: ``allow``
    # (default — new flows pass, off-list names are recorded),
    # ``static`` (the allowlist only; off-list names never resolve),
    # ``interactive`` (each new flow's first packet holds until a
    # decider allows or denies it). The allowlist is specs:
    # ``host``/``host:port`` names (a leading ``.`` includes
    # subdomains, ``*.`` matches subdomains only) gate at the
    # daemon's resolver; ``cidr[:port]`` address specs accept in the
    # per-VM chain.
    egress_mode: str | None = None
    egress_allowlist: list[str] | None = Field(default=None, max_length=256)
    # The owner-wide placeholder posture (#339, #1083): ``all``
    # (the default — owner-wide placeholder coverage arms this
    # workspace and its sentinel swaps on its tap) or ``scoped``
    # (only placeholders minted directly at it arm it; an
    # owner-wide sentinel used from it reads as an off-allowlist
    # sighting). Set at create and changeable later through
    # /secret-coverage.
    secret_coverage: str | None = None
    # First-boot provisioning (#41): a shell script (leading "#!") or
    # cloud-config YAML — cloud-init runs both — delivered on the
    # workspace's read-only cidata seed disk, composed beside the
    # identity's seeding script when a key is supplied (#111).
    # Create-time and immutable: a workspace keeps its payload until
    # it is deleted and recreated.
    user_data: str | None = Field(default=None, max_length=USER_DATA_MAX)
    # The identity (#486): the operator's public key line, or a
    # one-off supplied one (#132) — any well-formed key type.
    # Present → the daemon stores and seeds the public half only; no
    # private half ever reaches it. Absent → no key is seeded (a
    # deliberate keyless create; the guest answers the console
    # alone, #481).
    ssh_pubkey: str | None = Field(default=None, max_length=16384)
    # The workspace's login user (#248): recorded on the row, seeded
    # into the guest at first boot (the account and its authorized_keys
    # when the image does not ship it), and served back as the
    # client's default login. Create-time and immutable, like the
    # specs. Absent → no user is recorded: the guest still ships
    # root and its own msks account, and the client dials root
    # (#500); the CLI fills its invoking user's name before the
    # request ever leaves.
    user: str | None = Field(default=None, pattern=LOGIN_NAME_RE.pattern)
    # The workspace's host mounts (#620, part #624; #667): each
    # names a host path, the guest path it lands at, and a mode —
    # ``ro`` or ``rw``, defaulting to ``rw``. Set at create and
    # changeable later through the mounts route; a start attaches
    # the current set (next-start semantics, like resize). The
    # daemon runs each host path through the #667 gates, and the
    # row rules (canonical paths, mutual disjointness, a host
    # path once) apply in full.
    mounts: list[MountIn] | None = Field(default=None, max_length=64)


class MountIn(BaseModel):
    """One mount on the wire (#620, #672): a host path through
    the #667 gates, the absolute guest path, and the mode —
    ``rw`` when omitted. The trust decision precedes the mode:
    the root is allowed or the mount is refused. Unknown keys
    refuse (a typo'd ``modee`` must not silently drop the mode it
    misspelled, landing the trust-bearing default) — with one
    carried exception: ``share``, the #620 named form removed by
    #685, stays an accepted key so a pre-#685 client — or a row
    it reads back — can post its stored list; the parser drops
    the entry, so the set that carries it lands the row clean
    (the removal's migration story, and the reason the old
    client's mounts keep working across the upgrade)."""

    model_config = ConfigDict(extra="forbid")

    host: str | None = Field(default=None, min_length=1, max_length=4096)
    share: str | None = Field(default=None, min_length=1, max_length=256)
    guest: str = Field(min_length=1, max_length=4096)
    mode: str | None = Field(default=None, pattern="^(ro|rw)$")


class MountsSet(BaseModel):
    """The mounts route's body (#620, part #624): the full
    replacement list — an empty list clears the workspace's
    mounts. Setting them never touches a running VM; the next
    start attaches this set."""

    mounts: list[MountIn] = Field(max_length=64)


class WorkspaceClone(BaseModel):
    """The clone route's body (#773): the new workspace's name,
    under the create grammar — plus the one option the clone
    carries: ``copy_allowlist`` opts the clone into the source's
    egress allowlist (the default leaves it with the source, an
    empty list under the copied mode)."""

    name: str = Field(
        min_length=1, max_length=64, pattern=WORKSPACE_ID_PATTERN
    )
    copy_allowlist: bool = False


class WorkspaceRename(BaseModel):
    """The rename route's body (#1284): the workspace's new name,
    under the create grammar. The label alone moves — the id, the
    disks, and every other row fact stay exactly as they are."""

    name: str = Field(
        min_length=1, max_length=64, pattern=WORKSPACE_ID_PATTERN
    )
