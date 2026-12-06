"""Per-workspace persistent artifacts: root overlay + /home volume (#14).

A workspace owns its persistent artifacts, with lifetimes separate
from the VM's:

- the **root overlay** — a qcow2 copy-on-write file backed by the
  workspace's base image, under ``<state_dir>/vms/<id>/root.qcow2``.
  Root-filesystem writes (package installs, ``/etc`` edits) land in
  the overlay; the shared base stays pristine and every workspace on
  that image sees an unmodified copy of it.
- the **home volume** — an ext4 image file under
  ``<state_dir>/volumes/<id>.ext4``, attached as a second virtio-blk
  disk the guest mounts at /home (labeled ``msks-home``).
- the **seed disk** (#41) — present when the workspace carries a
  ``user_data`` payload, a supplied ssh key (#111, #486), an
  LLM proxy credential (#259), or host-share mounts (#620, part
  #623): a small iso9660
  image under ``<state_dir>/vms/<id>/seed.img`` labeled ``cidata``,
  attached read-only as a third virtio-blk disk. Its ``user-data``
  document is the operator payload composed with the identity's
  seeding script when a key was supplied — verbatim alone
  otherwise —
  plus a NoCloud ``meta-data`` (instance-id): exactly what
  cloud-init's datasource reads. It can embed tokens, so it is
  installed mode 0600 (the row that records the payload makes the
  same promise: the daemon creates its database file 0600). The
  mounts half renews per start: the marker beside the seed names
  the mount set it baked, and a start whose set differs rebuilds
  the seed (an instance-id suffix keyed to the change makes
  cloud-init re-run the script, whose prune half removes the
  dropped mounts' units) — the seed is create-once only for a
  workspace whose mount set never changes.

The first two are created at workspace create; all three survive
``stop``/``start`` and are removed with the workspace (the seed
rides the same vm directory — a crash mid-seed-build leaves only
its staging directory behind, which the same rmtree owns).
``ensure_artifacts`` builds each
artifact under a private temporary name and installs it with one
atomic rename: a file at the final path is always complete, so a
failed create (a missing tool, ENOSPC, a partial write) can never
leave a blank or half-written artifact for a retry — or a boot — to
mistake for valid. An existing artifact is left alone, so ``launch``
can heal artifacts a crash (or a pre-#14 workspace row) lost without
touching data that exists. ``remove_overlay`` is factory reset's
half — the root returns to the pristine base, the home volume keeps
its data, and the seed stays: it is immutable create-time input, so
a reset workspace re-provisions from it exactly as a fresh one
would (cloud-init's run-once state, the /var/lib/cloud cache, lives
on the overlay a reset drops). A crash mid-create leaves only
``*.tmp`` scratch behind: harmless debris, swept by the removal
helpers for the file-shaped artifacts and by the vm-dir rmtree for
the seed's staging directory.
"""

import asyncio
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

from .identity import compose_user_data
from .spec.failures import MicrovmError
from .spec.mounts import mounts_fingerprint, mounts_seed_block
from .spec.vm import VmSpec

MIB = 1024 * 1024
HOME_VOLUME_LABEL = "msks-home"
SEED_LABEL = "cidata"

#: The byte window home-volume export/import moves in (#80): 1 MiB —
#: per-window overhead is noise at this size, and the window is the
#: import's sparseness granularity (an all-zero window becomes a
#: hole, so smaller windows trade holes for many more seeks).
HOME_WINDOW_B = MIB

#: Where the ext4 magic sits in a volume file: the superblock starts
#: at byte 1024 and its magic (0xEF53, little-endian) is 56 bytes in.
#: A body without it is refused before it can replace a workspace's
#: /home and brick its next boot.
EXT4_MAGIC_OFFSET = 1080
EXT4_MAGIC = b"\x53\xef"

_tmp_counter = itertools.count()


def overlay_path(state_dir: Path, workspace_id: str) -> Path:
    """The root overlay: the file the VM's root disk boots from."""
    return state_dir / "vms" / workspace_id / "root.qcow2"


def home_volume_path(state_dir: Path, workspace_id: str) -> Path:
    """The /home volume: the ext4 file the guest mounts at /home."""
    return state_dir / "volumes" / f"{workspace_id}.ext4"


#: The sidecar beside a seed recording which interceptor CA the
#: seed's identity script carries (#485): the seed disk itself is
#: an iso9660 image, unreadable without mounting, so the renewal
#: check reads this instead. The value is the CA certificate's
#: sha256 — stable per certificate, changing exactly when the
#: staged cert must change.
SEED_CA_MARK = "seed-ca.sha"

#: The sidecar beside a seed recording which mount set the seed
#: baked (#620, part #623): the value is the set's fingerprint
#: (``mounts_fingerprint``), so a start compares the
#: row's current set against what the guest will boot with and
#: renews on a mismatch — the same evidence-shape the CA renewal
#: reads. The empty string is a real value: a seed baked for no
#: mounts renews the day the first mount arrives.
SEED_MOUNTS_MARK = "seed-mounts.sha"


def seed_ca_mark(vm_dir: Path) -> Path:
    """The seed's CA marker's path, inside the workspace's state
    directory."""
    return vm_dir / SEED_CA_MARK


def seed_mounts_mark(vm_dir: Path) -> Path:
    """The seed's mounts marker's path, inside the workspace's
    state directory."""
    return vm_dir / SEED_MOUNTS_MARK


def mounts_block_for(spec: VmSpec, vm_dir: Path) -> str:
    """The mounts half to bake into a seed being built now: the
    rendered set when the workspace mounts anything, the
    prune-only block when the previous seed carried units this
    one must remove (the all-mounts-removed renewal), and nothing
    for a workspace that never mounted — a payload-only seed
    keeps the #41 verbatim contract, its user-data the operator's
    document alone."""
    if spec.mounts:
        return mounts_seed_block(spec.mounts)
    marker = seed_mounts_mark(vm_dir)
    if marker.is_file() and marker.read_text() != mounts_fingerprint(()):
        return mounts_seed_block(())
    return ""


def ca_fingerprint(ca_pem: str) -> str:
    """The certificate's sha256 hex — the marker's value."""
    return hashlib.sha256(ca_pem.encode()).hexdigest()


def seed_path(state_dir: Path, workspace_id: str) -> Path:
    """The #41 seed disk: the cidata iso carrying the workspace's
    user_data, attached read-only beside the root and home disks."""
    return state_dir / "vms" / workspace_id / "seed.img"


def tmp_sibling(target: Path) -> Path:
    """A private scratch name beside ``target``.

    Unique per caller so concurrent ``ensure_artifacts`` for the same
    workspace never share a scratch file; the pid makes debris from
    a crashed creator identifiable on the host.
    """
    return target.with_name(
        f"{target.name}.{os.getpid()}-{next(_tmp_counter)}.tmp"
    )


def sweep_tmp_siblings(target: Path) -> None:
    """Remove scratch files left beside ``target`` by failed creates."""
    with contextlib.suppress(OSError):
        for debris in target.parent.glob(f"{target.name}.*.tmp"):
            debris.unlink(missing_ok=True)


async def ensure_artifacts(
    spec: VmSpec, settings, llm_port: int = 0, ca_pem: str | None = None
) -> None:
    """Create the workspace's overlay and home volume when absent.

    Each artifact is installed atomically (private scratch file, one
    rename), and a failure rolls back what *this call* installed: a
    failed overlay create takes the freshly-made volume with it, so
    the retry starts clean instead of meeting its own half-made pair
    at the next create (a strict-refusal wedge). Only a daemon crash
    mid-create can leave an orphan — the next create names it.
    """
    state_dir = settings.state_dir
    installed: list[Path] = []
    try:
        home = home_volume_path(state_dir, spec.workspace_id)
        if not home.is_file():
            await create_home_volume(home, spec, settings)
            installed.append(home)
        overlay = overlay_path(state_dir, spec.workspace_id)
        if not overlay.is_file():
            await create_overlay(spec, settings, overlay)
            installed.append(overlay)
        await ensure_seed(spec, settings, installed, llm_port, ca_pem)
    except BaseException:
        for artifact in installed:
            artifact.unlink(missing_ok=True)
        raise


async def ensure_seed(
    spec: VmSpec,
    settings,
    installed: list[Path],
    llm_port: int = 0,
    ca_pem: str | None = None,
) -> None:
    """Build the #41 seed when the workspace carries a payload — its
    own, the supplied ssh key's (#111, #486), its host-share
    mounts (#620, part #623), or its captured timezone (#633) —
    and the file is
    absent; a
    fresh build joins the rollback list. The proxy-environment leg
    (#259, #483) rides the same condition: a workspace whose tap
    will serve an LLM listener gets its MSKSWS_* exports even with
    no key and no payload of its own.

    An existing seed renews when its CA drifted (#485) or its
    baked mount set differs from the row's current one (#623) —
    each start runs this, so the guest boots with exactly the
    mounts this start attached. Every bake and renewal is one
    event on the seed epoch (#803): the caller bumps it on
    :func:`seed_bake_pending` ahead of this call, so any
    re-provision the bake triggers rotates the client's host-key
    cache however the bake's content hashes.
    """
    seed = seed_path(settings.state_dir, spec.workspace_id)
    if not seed_bake_pending(spec, settings, llm_port, ca_pem):
        return
    if seed.is_file():
        await renew_seed(spec, settings, llm_port, ca_pem, seed)
        return
    await create_seed(spec, settings, llm_port, ca_pem)
    installed.append(seed)


def seed_bake_pending(
    spec: VmSpec, settings, llm_port: int = 0, ca_pem: str | None = None
) -> bool:
    """Whether the next ``ensure_artifacts`` bakes or renews the
    seed (#803): an existing seed whose CA or baked mount set
    drifted, or an absent seed a payload rides. The caller bumps
    the row's seed epoch on this answer *before* the bake — the
    #697 lesson: a bump the bake never reaches over-counts a
    monotonic token harmlessly, while a bake the row never
    recorded is the silent refusal the epoch exists to prevent.
    The predicate and :func:`ensure_seed` share the decision by
    construction: the seed's own branch reads it."""
    seed = seed_path(settings.state_dir, spec.workspace_id)
    if seed.is_file():
        return seed_needs_renewal(seed.parent, ca_pem) or seed_mounts_stale(
            seed.parent, mounts_fingerprint(spec.mounts)
        )
    return seed_payload_present(spec, llm_port)


def seed_payload_present(spec: VmSpec, llm_port: int) -> bool:
    """Whether anything rides the seed for this spec: the
    operator's own payload, the supplied ssh key (#111, #486), the
    proxy environment a tap will serve (#259, #483), the
    host-share mounts whose units the script writes (#620, part
    #623), or the host's timezone captured at create (#633) — a
    non-UTC host gives every workspace a seed."""
    return (
        spec.user_data is not None
        or spec.ssh_pubkey is not None
        or llm_port != 0
        or bool(spec.mounts)
        or spec.timezone is not None
    )


def seed_mounts_stale(vm_dir: Path, fingerprint: str) -> bool:
    """Whether the seed beside the marker baked another mount set
    (#620, part #623). A present marker speaks plainly: a mismatch
    renews (the empty fingerprint mismatching a non-empty marker
    is the all-mounts-removed renewal, whose prune-only script
    removes the last units). An absent marker is the pre-#623
    shape: stale exactly when there are mounts to bake — a
    mountless seed from before the marker existed never renews
    for the marker's own sake."""
    marker = seed_mounts_mark(vm_dir)
    if marker.is_file():
        return marker.read_text() != fingerprint
    return fingerprint != ""


def seed_needs_renewal(vm_dir: Path, ca_pem: str | None) -> bool:
    """Whether an existing seed's staged CA drifted from *ca_pem*
    (#485): a certificate rides the seed and the marker beside it
    names another one (or none — the pre-#485 per-workspace
    shape)."""
    if ca_pem is None:
        return False
    return not seed_ca_is_current(vm_dir, ca_pem)


def seed_ca_is_current(vm_dir: Path, ca_pem: str) -> bool:
    """Whether the seed beside the marker carries *ca_pem* already.

    The seed disk itself is an iso9660 image, unreadable without
    mounting, so the marker beside it records the certificate its
    identity script staged (#485). An absent marker is the
    pre-#485 shape — a per-workspace CA the engine no longer signs
    with, whose every interception handshake would fail guest-side
    validation."""
    marker = seed_ca_mark(vm_dir)
    return marker.is_file() and marker.read_text() == ca_fingerprint(ca_pem)


def renewal_suffix(ca_pem: str | None, mounts_fp: str, seed_epoch: int) -> str:
    """The instance-id suffix a renewal pins (#485, #623, #1069):
    keyed to everything that can drift — the CA and the mount set
    — and to the row's seed epoch, so any change lands a new
    instance-id and cloud-init re-runs the seed script
    (idempotent by design; the operator's payload re-executes
    with the re-provision, the standing #485 trade).

    The epoch is the half that makes a returning mount set work
    (#1069): a suffix over content alone re-mints an id whose
    once-per-instance state (/var/lib/cloud/instances/<id>/ on
    the root overlay) the guest still holds, and cloud-init
    answers "already ran" without re-provisioning — the share
    never mounts. The counter bumps once per bake ahead of the
    renewal, and the spec reads it pre-bump, so every renewal
    hashes a value strictly larger than the last and no two
    renewals share an id. The launch-heal path — a seed lost and
    rebuilt at boot (``create_seed`` with ``renewing`` False) —
    still bakes the plain id; a healed seed whose content drifted
    from what the guest provisioned under that id keeps the
    pre-#1069 behavior."""
    digest = hashlib.sha256()
    digest.update((ca_pem or "").encode())
    digest.update(b"\x00")
    digest.update(mounts_fp.encode())
    digest.update(b"\x00")
    digest.update(str(seed_epoch).encode())
    return digest.hexdigest()[:12]


async def renew_seed(
    spec: VmSpec, settings, llm_port: int, ca_pem: str | None, seed: Path
) -> None:
    """Rebuild a seed whose staged CA drifted, so the guest
    re-provisions onto the daemon's certificate (#485).

    The rebuilt seed carries the daemon's certificate and an
    instance-id suffix keyed to it: cloud-init's run-once semantics
    key off instance-id, so the suffix is what makes the
    already-booted guest re-run the seed script (idempotent by
    design — keys and accounts are left alone when present). The
    operator's payload rides verbatim; it does re-execute with the
    re-provision. The renewal also sweeps the pre-#485
    per-workspace CA pair from the workspace's directory — its key
    stays interception-capable against a guest that still trusts
    its certificate."""
    await create_seed(spec, settings, llm_port, ca_pem, renewing=True)
    sweep_legacy_ca(seed.parent)


async def create_home_volume(target: Path, spec: VmSpec, settings) -> None:
    """Format one sparse, labeled ext4 volume and install it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = tmp_sibling(target)
    try:
        with scratch.open("wb") as handle:
            # Sparse: an idle volume costs its metadata, not its size.
            handle.truncate(spec.home_mib * MIB)
        await run_tool(
            [
                settings.mkfs_ext4,
                "-q",
                "-F",
                # One inode per 8 KiB, not ext4's one-per-16-KiB
                # default (#1428): a home volume holds whole user
                # homes, and the per-user installs make the
                # two-copy skeleton baseline ~35,000 files (pi's
                # ~17,000 per copy; Claude Code adds one big
                # binary). The default density's table starved
                # that baseline on #1428's floor-sized volume —
                # a copy failed with blocks free. The #1429 floor
                # rise puts the baseline at an eighth of a
                # floor-sized default table; the doubled density
                # stays as cheap insurance for a home grown dense
                # past its table, and costs ~3% of the volume.
                "-i",
                "8192",
                "-L",
                HOME_VOLUME_LABEL,
                str(scratch),
            ],
            "mkfs on the home volume",
        )
        install(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)


def install(scratch: Path, target: Path) -> None:
    """Move a finished artifact onto its final name.

    Same-directory rename, atomic on Linux. An OSError here (a
    concurrent removal sweeping the scratch file, a vanished
    directory) becomes a named error instead of a raw 500.
    """
    try:
        scratch.replace(target)
    except OSError as exc:
        raise MicrovmError(f"could not install {target}: {exc}") from exc


async def create_overlay(spec: VmSpec, settings, overlay: Path) -> None:
    """One qcow2 overlay over the workspace's base image.

    The base stays untouched; the overlay carries every root write.
    Its virtual size is the requested root size, never smaller than
    the base — a smaller disk would truncate the base filesystem.
    """
    base = spec.rootfs
    if not base.is_file():
        raise MicrovmError(f"base image for the overlay not found: {base}")
    size, base_format = await base_info(base, settings.qemu_img)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    scratch = tmp_sibling(overlay)
    try:
        await run_tool(
            [
                settings.qemu_img,
                "create",
                "-f",
                "qcow2",
                "-F",
                base_format,
                "-b",
                str(base),
                str(scratch),
                str(max(spec.root_mib * MIB, size)),
            ],
            "qemu-img create of the root overlay",
        )
        install(scratch, overlay)
    finally:
        scratch.unlink(missing_ok=True)


def seed_metadata(
    workspace_id: str, name: str | None, instance_suffix: str | None = None
) -> str:
    """The seed's ``meta-data``: cloud-init NoCloud keys.

    ``instance-id`` is the workspace id, so cloud-init's run-once
    semantics key off the workspace: a stop/start or a daemon restart
    never re-provisions. A factory reset DOES re-provision — the
    "already ran" state (/var/lib/cloud) lives on the overlay the
    reset drops. ``local-hostname`` is the workspace's creation
    name (#370), the minted id standing in for a nameless
    workspace, so the guest's hostname and shell prompt identify
    the workspace — DNS-label safe by construction, because the
    create endpoint's WORKSPACE_ID_PATTERN (the only writer of
    row names) admits [a-z0-9-] alone, which cannot break the
    YAML line it lands on. The name lands at first boot, and a
    factory reset re-provisions from the seed with it; a launch
    heal rebuilds a lost seed carrying the name too, but a guest
    that booted before #370 keeps the hostname it already has
    there — cloud-init sets the hostname per instance, and its
    per-boot update leaves a hostname it never set untouched, so
    only a factory reset moves an older workspace's.
    """
    hostname = name or workspace_id
    instance = workspace_id + (
        f"-{instance_suffix}" if instance_suffix else ""
    )
    return f"instance-id: {instance}\nlocal-hostname: {hostname}\n"


#: The pre-#485 per-workspace CA pair's names — the literals the
#: sweep needs; ``interceptor.ca`` owns the canonical constants, and
#: the sweep's test pins the two in step (persist is a storage leaf
#: and imports no interceptor).
LEGACY_CA_KEY = "interceptor-ca.key"
LEGACY_CA_CERT = "interceptor-ca.crt"


def sweep_legacy_ca(vm_dir: Path) -> None:
    """Remove a pre-#485 per-workspace interceptor CA pair from the
    workspace's state directory (#485): nothing reads it, and the
    key remains interception-capable against any guest whose trust
    store still holds its certificate — swept the moment the
    workspace's seed is renewed past it."""
    (vm_dir / LEGACY_CA_KEY).unlink(missing_ok=True)
    (vm_dir / LEGACY_CA_CERT).unlink(missing_ok=True)


def install_marker(marker: Path, value: str) -> None:
    """Write the CA marker atomically (the same house shape)."""
    stage = tmp_sibling(marker)
    stage.parent.mkdir(parents=True, exist_ok=True)
    stage.write_text(value, encoding="utf-8")
    install(stage, marker)


async def create_seed(
    spec: VmSpec,
    settings,
    llm_port: int = 0,
    ca_pem: str | None = None,
    *,
    renewing: bool = False,
) -> None:
    """Build and install the workspace's #41 seed disk.

    mkisofs packs the staged ``user-data``/``meta-data`` into a
    scratch iso9660 volume labeled ``cidata`` — the exact layout
    cloud-init's NoCloud datasource expects — and the finished image
    is installed with the house atomic rename, mode 0600 (the payload
    can embed tokens). The staged user-data is the composed document:
    the operator's payload beside the identity's seeding
    script when a key was supplied (#111, #486), the operator's
    payload
    verbatim otherwise.
    """
    target = seed_path(settings.state_dir, spec.workspace_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The CA marker rides the same install as the seed (#485): the
    # renewal check reads it instead of the iso.
    marker = seed_ca_mark(target.parent)
    marker_built = ca_pem is not None
    # The staging directory keeps the tmp_sibling shape, so a crash
    # mid-build leaves visibly-temporary debris inside the vm dir
    # (removed with the workspace by the vm-dir rmtree). 0700 beats
    # the umask: the plaintext payload must not be readable by other
    # local users for the duration of the build — or forever, if a
    # crash leaves the staging directory behind (tls.py's no-window
    # rule for private keys).
    stage = tmp_sibling(target)
    stage.mkdir(mode=0o700)
    suffix = (
        renewal_suffix(
            ca_pem, mounts_fingerprint(spec.mounts), spec.seed_epoch
        )
        if renewing
        else None
    )
    try:
        # The bake gate (seed_bake_pending) reached this seed only
        # because something rides it; compose_user_data answers
        # None when nothing does, and that answer never gets here
        # — a riderless workspace bakes no seed at all.
        user_data = compose_user_data(
            spec.user_data,
            spec.ssh_pubkey,
            spec.login_user,
            llm_port,
            ca_pem,
            mounts_block_for(spec, target.parent),
            spec.timezone,
        )
        assert user_data is not None
        (stage / "user-data").write_text(user_data, encoding="utf-8")
        (stage / "meta-data").write_text(
            seed_metadata(
                spec.workspace_id,
                spec.name,
                # A renewal re-provisions the guest (cloud-init keys
                # off instance-id), so the suffix rides ONLY the
                # renewal path: a fresh seed keeps the plain id, a
                # renewed one pins the CA and mount set it carries
                # (#485, #623).
                instance_suffix=suffix,
            ),
            encoding="utf-8",
        )
        image = stage / "seed.img"
        await run_tool(
            [
                settings.mkisofs,
                "-quiet",
                "-output",
                str(image),
                "-volid",
                SEED_LABEL,
                "-joliet",
                "-rock",
                "user-data",
                "meta-data",
            ],
            "mkisofs on the cidata seed",
            cwd=stage,
        )
        image.chmod(0o600)
        install(image, target)
        if marker_built:
            install_marker(marker, ca_fingerprint(ca_pem))
        # The mounts marker rides every install (#623): the empty
        # set included, so the first mount on a mountless workspace
        # reads as the drift it is.
        install_marker(
            seed_mounts_mark(target.parent), mounts_fingerprint(spec.mounts)
        )
    finally:
        shutil.rmtree(stage, ignore_errors=True)


async def base_info(
    base: Path, qemu_img: str, what: str = "the base image"
) -> tuple[int, str]:
    """An image's ``(virtual size, format)`` from qemu-img info —
    ``what`` names the artifact in a failure's message (the resize
    route probes overlays, not base images)."""
    output = await run_tool(
        [qemu_img, "info", "--output=json", str(base)],
        f"qemu-img info on {what}",
    )
    try:
        document = json.loads(output)
        return int(document["virtual-size"]), str(document["format"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise MicrovmError(
            f"qemu-img info returned no virtual-size for {base}"
        ) from exc


async def run_tool(
    argv: list[str],
    what: str,
    cwd: Path | None = None,
    ok_returncodes: tuple[int, ...] = (),
) -> bytes:
    """Run one host tool; a failure becomes a named operator error.

    stderr stays out of the captured stdout: ``qemu-img info`` is
    parsed as JSON, and a chatty warning line ahead of the document
    must not turn into a spurious parse failure. ``cwd`` serves the
    seed build (mkisofs takes the payload paths relative to its
    staging directory). ``ok_returncodes`` widens success past 0 —
    e2fsck's exit code is a bitmask where 1 and 2 mean "errors
    corrected" (a corrected volume is the tool doing its job), and
    4 and up are the failures.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=None if cwd is None else str(cwd),
        )
    except FileNotFoundError as exc:
        raise MicrovmError(f"{what}: tool not found: {argv[0]}") from exc
    output, err = await proc.communicate()
    if proc.returncode not in ok_returncodes + (0,):
        detail = (output + err).decode(errors="replace").strip()[:400]
        raise MicrovmError(f"{what} failed ({proc.returncode}): {detail}")
    return output


async def volume_check(target: Path, settings) -> None:
    """Quiet the home volume's journal before a move (#184).

    e2fsck runs with ``-fy`` and the exit-code mask that accepts its
    "errors corrected" bits — a volume a hard stop left dirty is
    corrected here, corrections being that tool's job. A failure past
    the mask (4 and up: uncorrectable, operational, usage) raises and
    is the daemon's to answer (503), never a client-fixable shrink
    refusal.
    """
    await run_tool(
        [settings.e2fsck, "-fy", str(target)],
        "e2fsck on the home volume",
        ok_returncodes=(1, 2),
    )


def volume_direction(target: Path, home_mib: int) -> str:
    """ "grew" or "shrank" by the FILE's size, not any row's — the
    volume file is the truth an import may have swapped in at any
    size (#187 review round 2)."""
    if home_mib * MIB > target.stat().st_size:
        return "grew"
    return "shrank"


async def volume_move(target: Path, home_mib: int, settings) -> str:
    """Move the home volume's filesystem to ``home_mib`` MiB and the
    file with it; returns the executed direction.

    A grow truncates the file up and lets resize2fs expand onto the
    new bytes; a shrink asks resize2fs to contract first (it refuses
    below the filesystem's used blocks) and truncates the file down
    only after the filesystem agreed.
    """
    if volume_direction(target, home_mib) == "grew":
        with target.open("r+b") as handle:
            handle.truncate(home_mib * MIB)
        await run_tool(
            [settings.resize2fs, str(target)],
            "resize2fs (grow) on the home volume",
        )
        return "grew"
    await run_tool(
        [settings.resize2fs, str(target), f"{home_mib}M"],
        "resize2fs (shrink) on the home volume",
    )
    with target.open("r+b") as handle:
        handle.truncate(home_mib * MIB)
    return "shrank"


async def resize_home_volume(target: Path, home_mib: int, settings) -> str:
    """Check, then move: the composition the direct callers use.

    The route calls :func:`volume_check` and :func:`volume_move`
    separately so an e2fsck failure keeps its 503 while a refused
    shrink maps to the client-fixable 409."""
    await volume_check(target, settings)
    return await volume_move(target, home_mib, settings)


async def grow_overlay(overlay: Path, root_mib: int, settings) -> None:
    """Extend the qcow2 overlay's virtual size (#184).

    Grow only: the guest's partition table and root filesystem sit
    inside, and only the guest can move them down (the boot's
    cloud-init growpart fills a grown device for free, nothing
    shrinks one). qemu-img itself refuses shrinking qcow2 with a
    snapshot, so the route refuses first with the honest message.
    """
    await run_tool(
        [settings.qemu_img, "resize", str(overlay), str(root_mib * MIB)],
        "qemu-img resize of the root overlay",
    )


def remove_overlay(state_dir: Path, workspace_id: str) -> bool:
    """Delete the root overlay; False when there was none to delete."""
    overlay = overlay_path(state_dir, workspace_id)
    sweep_tmp_siblings(overlay)
    try:
        overlay.unlink()
        return True
    except FileNotFoundError:
        return False


def remove_home_volume(state_dir: Path, workspace_id: str) -> None:
    """Delete the home volume file (idempotent)."""
    home = home_volume_path(state_dir, workspace_id)
    sweep_tmp_siblings(home)
    home.unlink(missing_ok=True)


#: Linux's ``FICLONE`` ioctl (``_IOW(0x94, 9, int)``): one call
#: that makes the destination share the source's blocks wherever
#: the filesystem supports reflinks (btrfs, XFS). A filesystem
#: without reflink support answers ``EOPNOTSUPP``/``EINVAL`` and
#: the caller takes the windowed fallback — the same request on a
#: non-Linux host answers the kernel's own refusal, so the
#: fallback serves there too.
FICLONE = 0x40049409


def clone_file(source: Path, target: Path) -> None:
    """One artifact's full-fork copy (#773): the target lands with
    the source's bytes at the source's cost wherever the
    filesystem can share blocks, and at the source's allocated
    cost where it cannot.

    Reflink first: one ``FICLONE`` makes the copy share the
    source's extents (nothing but metadata moves). Where the
    filesystem refuses, the windowed fallback copies in home-
    volume windows and leaves all-zero windows as holes, so a
    sparse artifact stays sparse. Either way the copy builds under
    a private scratch name and lands with one atomic rename.

    Strict on leftovers, like ``ensure_artifacts``: a target that
    already exists is a previous workspace's debris, never data
    to adopt; a source that is missing is named rather than
    silently skipped (a clone that carried a blank disk would lie
    about being a fork)."""
    if target.exists():
        raise MicrovmError(
            f"artifact for the clone already exists: {target}; "
            "remove it (or restore the workspace row) first"
        )
    if not source.is_file():
        raise MicrovmError(
            f"cannot clone {source}: the file is missing; a start "
            "of the source would rebuild it blank"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = tmp_sibling(target)
    try:
        if reflink_copy(source, scratch):
            install(scratch, target)
        else:
            windowed_copy(source, scratch)
            install(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)


def reflink_copy(source: Path, scratch: Path) -> bool:
    """Whether one ``FICLONE`` cloned the whole file (the caller
    unlinks the empty scratch and takes the windowed fallback
    when it did not)."""
    src_fd = os.open(source, os.O_RDONLY)
    try:
        dst_fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.ioctl(dst_fd, FICLONE, src_fd)
            return True
        except OSError:
            return False
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


def windowed_copy(source: Path, scratch: Path) -> None:
    """The fallback copy: home-volume windows, all-zero windows
    left as holes (a hole reads as zeros, so the content is
    byte-identical for any file), the rest written at its offset,
    then fsync before the caller's rename."""
    with open(source, "rb") as reader, open(scratch, "r+b") as writer:
        offset = 0
        while window := reader.read(HOME_WINDOW_B):
            if window.strip(b"\x00"):
                writer.seek(offset)
                writer.write(window)
            offset += len(window)
        writer.truncate(offset)
        writer.flush()
        os.fsync(writer.fileno())


def open_sized(path: Path) -> tuple[int, int]:
    """Open a volume for streaming and fstat the open fd (#80).

    The size comes from the open fd, not the path: a file renamed
    over the path after this point changes nothing about the body
    this fd yields, so the served length stays honest. Raw fds, not
    buffered handles: a late threadpool read after a close sees
    EBADF (well-defined) instead of racing buffered state.
    """
    fd = os.open(path, os.O_RDONLY)
    return fd, os.fstat(fd).st_size


async def read_volume(fd: int) -> AsyncIterator[bytes]:
    """Yield an open volume fd's bytes in export windows (#80).

    Each window's read runs off the event loop (streaming a 2 GiB
    volume must not stall the daemon); the caller owns the fd, and
    os-level reads stay EBADF-safe against the caller's close.
    """
    while window := await asyncio.to_thread(os.read, fd, HOME_WINDOW_B):
        yield window


async def import_home_volume(
    state_dir: Path,
    workspace_id: str,
    chunks: AsyncIterator[bytes],
    floor_b: int = 0,
) -> int:
    """Install an uploaded ext4 image as the workspace's volume (#80).

    The body streams into a private scratch sibling in aligned
    windows; an all-zero window writes nothing (the seek past it and
    the final truncate re-create it as a sparse hole), so a blank
    volume round-trips at its data's cost, not its nominal size. The
    ext4 magic is checked as the prefix arrives (a wrong file is
    refused at kilobyte cost, not its full size) and again before
    the atomic install for short bodies: a refused body leaves the
    old volume in place, and the ``finally`` sweeps the scratch
    either way. ``floor_b`` is the home floor in bytes (#1429): a
    body whose pinned size lands under it is refused the same way,
    before the install — an imported volume below the floor cannot
    hold the skeleton copies a first boot makes, the exact failure
    the create and resize gates refuse.
    """
    home = home_volume_path(state_dir, workspace_id)
    home.parent.mkdir(parents=True, exist_ok=True)
    scratch = tmp_sibling(home)
    pending = bytearray()
    total = 0
    checked = False
    fd = os.open(str(scratch), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        async for chunk in chunks:
            pending += chunk
            if not checked and len(pending) > EXT4_MAGIC_OFFSET + 1:
                require_ext4_prefix(bytes(pending[: EXT4_MAGIC_OFFSET + 2]))
                checked = True
            total = await drain_windows(fd, pending, total)
        total = await finish_volume(fd, scratch, pending, total, checked)
        if total < floor_b:
            raise ValueError(
                "the imported home volume is "
                f"{total // (1024 * 1024)} MiB; a workspace home must be "
                f"at least {floor_b // (1024 * 1024)} MiB to hold the "
                "skeleton copies its first boot makes"
            )
        install(scratch, home)
        return total
    finally:
        os.close(fd)
        scratch.unlink(missing_ok=True)


async def finish_volume(
    fd: int, scratch: Path, pending: bytearray, total: int, checked: bool
) -> int:
    """The stream's tail: settle the partial window, refuse a short
    body the prefix check never saw, and pin the file's size."""
    if pending:
        await settle_window(fd, bytes(pending), total)
        total += len(pending)
    if not checked:
        validate_ext4(scratch, total)
    await asyncio.to_thread(os.ftruncate, fd, total)
    return total


async def drain_windows(fd: int, pending: bytearray, total: int) -> int:
    """Settle every full window buffered in ``pending``; the new
    stream position."""
    while len(pending) >= HOME_WINDOW_B:
        window = bytes(pending[:HOME_WINDOW_B])
        del pending[:HOME_WINDOW_B]
        await settle_window(fd, window, total)
        total += len(window)
    return total


async def settle_window(fd: int, window: bytes, position: int) -> None:
    """One window at its stream position: zeros leave a hole, data
    is written (off the event loop)."""
    if window.count(0) == len(window):
        return
    await asyncio.to_thread(place_window, fd, window, position)


def place_window(fd: int, window: bytes, position: int) -> None:
    """Write one window at its stream position (a threadpool body).

    ``pwrite`` places the window without a shared file offset, and a
    1 MiB pwrite to a regular file completes in one call.
    """
    os.pwrite(fd, window, position)


def require_ext4_prefix(head: bytes) -> None:
    """Refuse a body whose first bytes lack the ext magic (#80).

    The magic sits ~1 KiB into the image, so the refusal fires as
    soon as the prefix arrives — a wrong file costs kilobytes of
    scratch, not its full size. The magic is the ext-family's
    (ext2/3/4 share it); the daemon serves volumes it or mkfs.ext4
    made.
    """
    if head[EXT4_MAGIC_OFFSET : EXT4_MAGIC_OFFSET + 2] != EXT4_MAGIC:
        raise ValueError(
            "the request body is not an ext4 image "
            f"(the ext4 magic at byte {EXT4_MAGIC_OFFSET} is missing)"
        )


def validate_ext4(scratch: Path, total: int) -> None:
    """The short-body backstop: refuse empties and bodies too short
    to carry the magic at all."""
    if total == 0:
        raise ValueError(
            "the request body is empty; a home volume is an ext4 image"
        )
    with scratch.open("rb") as handle:
        require_ext4_prefix(handle.read(EXT4_MAGIC_OFFSET + 2))
